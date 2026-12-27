"""Cargo workspaces and Dioxus applications using Forge-governed tools."""

from __future__ import annotations

import sys
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Mapping

from .build_contract import Request
from .build_invocation import invocation_snapshot
from .build_ops import remove_generated, validate_generated_path
from .config import RepoConfig
from .process import require_command, run_command, run_program
from .run_identity import BuildRecord
from .run_spec import RunSpec, launch_run
from .rust_environment import resolve_environment
from .rust_governance import (
    locked_dependency_report,
    validate_rust_project,
    workspace_dependencies,
)
from .rust_patches import validate_patch_inputs
from .rust_project import PROJECT_CONFIG_NAME, load_rust_project
from .rust_variants import RustTarget as RustTarget
from .rust_variants import cargo_build_flags, dioxus_command
from .rust_workspace import RustWorkspaceManager
from .state_io import digest_json

RUST_ACTIONS = ("doctor", "check", "build", "rebuild", "test", "run", "dev", "clean", "fetch")
PREPARE_CARGO_TOOLS_ACTIONS = {"check", "build", "rebuild", "test", "dev", "fetch"}
PREPARE_SOURCE_ACTIONS = {"build", "rebuild", "dev", "fetch"}


def check_linux_dioxus_desktop(environment: dict[str, str]) -> None:
    pkg_config = require_command("pkg-config")
    run_command([pkg_config, "--exists", "webkit2gtk-4.1", "libsoup-3.0"], env=environment)

    # libxdo-sys passes -lxdo directly. The Debian development package has no pkg-config file.
    compiler = require_command("cc")
    with tempfile.TemporaryDirectory(prefix="forge-xdo-link-") as directory:
        result = run_command(
            [compiler, "-shared", "-nostdlib", "-Wl,--no-as-needed", "-o", Path(directory) / "probe.so", "-lxdo"],
            env=environment, check=False, capture_output=True,
        )
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(
            f"Dioxus Desktop cannot link libxdo (-lxdo). Install libxdo-dev on Debian/Ubuntu.\n{detail}"
        )


@dataclass(frozen=True)
class RustOptions:
    platform: str | None

    @classmethod
    def from_request(cls, request: Request) -> RustOptions:
        platform = getattr(request.options, "platform", None)
        if platform is not None and not isinstance(platform, str):
            raise ValueError("Rust platform must be a string")
        return cls(platform)


class RustEngine:
    def __init__(
        self,
        root: Path,
        config: RepoConfig,
        targets: Mapping[str, RustTarget],
        target_dir: Path,
        *,
        support_packages: tuple[str, ...] = (),
        prepare_assets: Callable[[Request, tuple[str, ...]], None] | None = None,
        validate_assets: Callable[[Request, tuple[str, ...]], None] | None = None,
        application_environment: Callable[[Request, str], dict[str, str]] | None = None,
    ) -> None:
        self.root = root
        self.config = config
        self.targets = targets
        self.target_dir = target_dir
        self.support_packages = support_packages
        self.prepare_assets = prepare_assets
        self.validate_assets = validate_assets
        self.application_environment = application_environment

    def manager(self) -> RustWorkspaceManager:
        return RustWorkspaceManager(
            load_rust_project(self.root, self.config.forge_root),
            replace(self.config, env=dict(self.config.env)),
        )

    def invocation_manager(self) -> RustWorkspaceManager:
        return invocation_snapshot(self, self.manager)

    def platform(self, request: Request, target: RustTarget) -> str | None:
        return invocation_snapshot((self, "options"), lambda: RustOptions.from_request(request)).platform or (
            target.platforms[0] if target.platforms else None
        )

    def dioxus_capability(self, request: Request, target: RustTarget) -> str | None:
        if target.kind == "cargo":
            return None
        if target.kind == "fullstack" or self.platform(request, target) == "web":
            return "dioxus-web-fullstack"
        return "dioxus-desktop"

    def artifact(self, request: Request, name: str) -> Path:
        target = self.targets[name]
        platform = self.platform(request, target)
        if target.example is not None:
            suffix = ".exe" if sys.platform == "win32" else ""
            return self.target_dir / request.profile / "examples" / f"{target.example}{suffix}"
        if target.kind == "fullstack":
            return self.target_dir / "dx" / target.package / request.profile / "web" / "server"
        if platform and platform != "desktop":
            return self.target_dir / "dx" / target.package / request.profile / platform / "public"
        return self.target_dir / request.profile / (target.artifact_name or target.package)

    def resolve_run(
        self, request: Request, name: str, *, manager: RustWorkspaceManager | None = None,
    ) -> RunSpec:
        artifact = self.artifact(request, name)
        target = self.targets[name]
        environment = self._run_environment(request, manager or self.manager(), name)
        if self.application_environment:
            environment.update(self.application_environment(request, name))
        if target.kind == "fullstack":
            environment.setdefault("IP", "127.0.0.1")
            environment.setdefault("PORT", "8080")
            environment.setdefault("DIOXUS_PUBLIC_PATH", str(artifact.parent / "public"))
        if artifact.is_dir():
            return RunSpec(
                Path(sys.executable),
                ("-m", "http.server", "8080", "--bind", "127.0.0.1", "--directory",
                 str(artifact), *request.arguments), artifact, environment,
            )
        directory = target.directory if target.example is not None else artifact.parent
        return RunSpec(artifact, request.arguments, directory, environment)

    def validate_request(self, request: Request, names: tuple[str, ...]) -> None:
        platform = invocation_snapshot((self, "options"), lambda: RustOptions.from_request(request)).platform
        for name in names:
            target = self.targets[name]
            if target.example is not None:
                if (
                    not target.example.strip()
                    or Path(target.example).name != target.example
                    or target.example in {".", ".."}
                    or "\\" in target.example
                    or ":" in target.example
                ):
                    raise ValueError("example must be a nonempty Cargo target name, not a path")
                if target.kind != "cargo" or target.platforms or target.artifact_name is not None:
                    raise ValueError("example requires a plain Cargo target without artifact_name")
            if target.artifact_name is not None and (
                not target.artifact_name
                or Path(target.artifact_name).name != target.artifact_name
                or target.artifact_name in {".", ".."}
                or "\\" in target.artifact_name
            ):
                raise ValueError("artifact_name must be a single output filename")
            if (target.kind != "cargo" or target.platforms) and (target.artifact_name or target.features):
                raise ValueError("artifact_name and features require a plain Cargo target")
            if any(not feature or feature.startswith("-") for feature in target.features):
                raise ValueError("Cargo target features must be nonempty feature names")
            if platform is not None and platform not in target.platforms:
                raise ValueError(f"platform {platform} is not supported by {name}")
            if (
                request.action == "test"
                and target.kind != "fullstack"
                and self.platform(request, target) in {"web", "android", "ios"}
            ):
                raise ValueError("selected platform has no host test harness")
            if request.action == "run" and self.platform(request, target) in {"android", "ios"}:
                raise ValueError("mobile delivery requires an explicit device workflow, not run")

    def describe(self, request: Request, names: tuple[str, ...]) -> Mapping[str, object]:
        result: dict[str, object] = {
            "native_engine": "cargo/dioxus",
            "target_dir": str(self.target_dir),
            "native_profile": request.cargo_profile,
            "artifacts": {name: str(self.artifact(request, name)) for name in names},
            "features": {name: list(self.targets[name].features) for name in names},
            "examples": {
                name: self.targets[name].example
                for name in names if self.targets[name].example is not None
            },
            "run_directories": {
                name: str(self.targets[name].directory)
                for name in names if self.targets[name].example is not None
            },
        }
        if (self.root / PROJECT_CONFIG_NAME).is_file():
            project = self.invocation_manager().project
            if project.native_dependencies:
                result["dependency_prefix"] = str(self.config.layout(request.cmake_profile).prefix)
        if request.action == "metadata":
            project = self.invocation_manager().project
            validate_rust_project(project)
            result.update(
                manifest=str(project.manifest),
                toolchain=project.toolchain_spec["channel"],
                native_dependencies=project.native_dependencies,
                source_patches=project.source_patches,
                capabilities=project.capabilities,
                dependencies={
                    name: value
                    for name, value in workspace_dependencies(project).items()
                    if not isinstance(value, dict) or "path" not in value
                },
                locked_dependencies=locked_dependency_report(project),
            )
        if request.action in {"clean", "rebuild"}:
            result.update(
                clean_scope="workspace/profile (including Dioxus output)",
                affected=list(self.targets),
                affected_artifacts={
                    name: str(self.artifact(request, name)) for name in self.targets
                },
                clean_paths=[str(path) for path in self.cleanup_paths(request)],
            )
        if request.action in {"check", "test"}:
            result["support_packages"] = self.support_packages
            result["format_scope"] = "entire Cargo workspace (check only)"
        return result

    def environment(self, request: Request, manager: RustWorkspaceManager) -> dict[str, str]:
        environment, _ = self._resolved_environment(request, manager)
        return environment

    def _resolved_environment(
        self, request: Request, manager: RustWorkspaceManager,
    ) -> tuple[dict[str, str], str | None]:
        environment, fingerprint = resolve_environment(
            manager.project, manager.repo_config, build_type=request.cmake_profile,
        )
        environment.update(
            CARGO_TARGET_DIR=str(self.target_dir),
            CARGO_BUILD_JOBS=str(request.jobs),
            RUSTUP_TOOLCHAIN=str(manager.project.toolchain_spec["channel"]),
        )
        return environment, fingerprint

    def _build_identity(self, request: Request, name: str, fingerprint: str) -> BuildRecord:
        target = self.targets[name]
        artifact = self.artifact(request, name)
        inputs = digest_json([
            fingerprint, request.profile, name, target.package, target.example, target.features,
            self.platform(request, target), str(artifact),
        ])
        return BuildRecord(artifact.with_name(f".{artifact.name}.zeta-build.json"), artifact, inputs)

    def _run_environment(
        self, request: Request, manager: RustWorkspaceManager, name: str,
    ) -> dict[str, str]:
        target = self.targets[name]
        if (not manager.project.native_dependencies or target.kind == "fullstack"
                or self.platform(request, target) not in {None, "desktop"}):
            return self.environment(request, manager)
        environment, fingerprint = self._resolved_environment(request, manager)
        if fingerprint:
            self._build_identity(request, name, fingerprint).verify()
        return environment

    def preflight(self, request: Request, names: tuple[str, ...]) -> None:
        if not self.target_dir.resolve().is_relative_to(self.root.resolve()):
            raise RuntimeError("Cargo target directory must belong to the project")
        if request.action in {"clean", "rebuild"}:
            for path in self.cleanup_paths(request):
                validate_generated_path(path, self.root)
        if request.action == "clean":
            return
        manager = self.invocation_manager()
        manager.validate()
        capabilities: set[str] = set()
        for name in names:
            capability = self.dioxus_capability(request, self.targets[name])
            if capability is None:
                continue
            if capability not in manager.project.capabilities:
                raise RuntimeError(
                    f"Rust target {name!r} requires capability {capability!r}"
                )
            capabilities.add(capability)
        if request.action == "run":
            artifact = self.artifact(request, names[0])
            if not artifact.exists():
                raise RuntimeError(f"built artifact is missing: {artifact}")
            if manager.project.native_dependencies:
                self._run_environment(request, manager, names[0])
            if self.application_environment:
                self.application_environment(request, names[0])
        else:
            doctor_options = {"pending_source": True} if request.action in PREPARE_SOURCE_ACTIONS else {}
            manager.doctor(
                build_type=request.cmake_profile,
                capabilities=capabilities,
                check_cargo_tools=request.action not in PREPARE_CARGO_TOOLS_ACTIONS,
                **doctor_options,
            )
            if (
                request.action != "fetch"
                and sys.platform.startswith("linux")
                and any(
                    self.targets[name].kind != "cargo"
                    and self.platform(request, self.targets[name]) == "desktop"
                    for name in names
                )
            ):
                check_linux_dioxus_desktop(self.config.env)
        if self.validate_assets:
            self.validate_assets(request, names)

    def prepare(self, request: Request, names: tuple[str, ...]) -> None:
        if request.action not in PREPARE_CARGO_TOOLS_ACTIONS:
            return
        manager = self.invocation_manager()
        if request.action in PREPARE_SOURCE_ACTIONS:
            from .rust_patches import prepare_patches

            validate_patch_inputs(manager.project, manager.repo_config)
            prepare_patches(manager.project, manager.repo_config)
        for cargo_tool in self.cargo_tools(manager, request, names):
            manager.ensure_cargo_tool(cargo_tool)
        manager.validate_snapshot()
        self.environment(request, manager)

    def cargo_tools(
        self, manager: RustWorkspaceManager, request: Request, names: tuple[str, ...],
    ) -> tuple[str, ...]:
        cargo_tools: set[str] = set()
        for name in names:
            capability = self.dioxus_capability(request, self.targets[name])
            if capability is not None:
                cargo_tools.add(str(manager.project.catalog.capabilities[capability]["cargo-tool"]))
        return tuple(sorted(cargo_tools))

    def cargo(
        self, manager: RustWorkspaceManager, request: Request, *args: str, build_name: str | None = None,
    ) -> None:
        identity = None
        if build_name and manager.project.native_dependencies:
            environment, fingerprint = self._resolved_environment(request, manager)
            if fingerprint:
                identity = self._build_identity(request, build_name, fingerprint)
                identity.path.unlink(missing_ok=True)
        else:
            environment = self.environment(request, manager)
        run_command(manager.cargo_command(*args), cwd=manager.project.workspace_dir, env=environment)
        if identity:
            identity.record_success()

    def dx(
        self, manager: RustWorkspaceManager, request: Request, target: RustTarget, action: str
    ) -> None:
        command = dioxus_command(
            manager.require_cargo_tool("dioxus-cli"), request, target,
            self.platform(request, target), action,
        )
        if action == "serve":
            run_program(command, cwd=target.directory, env=self.environment(request, manager))
        else:
            run_command(command, cwd=target.directory, env=self.environment(request, manager))

    def cleanup_paths(self, request: Request) -> tuple[Path, ...]:
        native = "dev" if request.profile == "debug" else "release"
        profiles = (request.profile, f"server-{native}", f"wasm-{native}")
        paths = [self.target_dir / profile for profile in profiles]
        # Cargo places cross-compiled outputs under a target-triple directory.
        # Enumerate only project-owned native output parents, never source trees.
        if self.target_dir.is_dir():
            for directory in sorted(self.target_dir.iterdir()):
                if directory.is_dir() and directory.name not in {*profiles, "dx"}:
                    paths.extend(
                        directory / profile
                        for profile in profiles
                        if (directory / profile).exists()
                    )
        paths.extend(
            self.target_dir / "dx" / target.package / request.profile
            for target in self.targets.values()
        )
        return tuple(dict.fromkeys(paths))

    def clean(self, request: Request) -> None:
        paths = self.cleanup_paths(request)
        for path in paths:
            validate_generated_path(path, self.root)
        for path in paths:
            remove_generated(path, self.root)

    def build(
        self, manager: RustWorkspaceManager, request: Request, names: tuple[str, ...]
    ) -> None:
        for name in names:
            target = self.targets[name]
            platform = self.platform(request, target)
            if target.kind == "fullstack" or platform not in {None, "desktop"}:
                self.dx(manager, request, target, "build")
            else:
                self.cargo(
                    manager,
                    request,
                    "build",
                    "--locked",
                    "--profile",
                    request.cargo_profile,
                    "-p",
                    target.package,
                    *cargo_build_flags(target, platform),
                    build_name=name,
                )

    def validate_code(
        self, manager: RustWorkspaceManager, request: Request, names: tuple[str, ...]
    ) -> None:
        if request.action == "check":
            self.cargo(manager, request, "fmt", "--all", "--", "--check")
        selected = [(self.targets[name].package, self.targets[name]) for name in names]
        selected.extend(
            (name, None) for name in self.support_packages if name not in {p for p, _ in selected}
        )
        for package, target in selected:
            selector = (
                ("--example", target.example)
                if target and target.example is not None else ("--all-targets",)
            )
            variants: tuple[tuple[str, ...], ...] = ((),)
            if target and target.features:
                variants = (("--features", ",".join(target.features)),)
            if target and target.kind == "fullstack":
                variants = (("--no-default-features", "--features", "server"),)
                if request.action == "check":
                    variants += (
                        (
                            "--no-default-features",
                            "--features",
                            "web",
                            "--target",
                            "wasm32-unknown-unknown",
                        ),
                    )
            elif target and self.platform(request, target):
                variants = (
                    ("--no-default-features", "--features", self.platform(request, target)),
                )
                if self.platform(request, target) == "web":
                    if request.action == "test":
                        raise RuntimeError(
                            "web-only tests require a browser harness; host tests use the desktop target"
                        )
                    variants = (variants[0] + ("--target", "wasm32-unknown-unknown"),)
            for variant in variants:
                for action in ("check", "clippy") if request.action == "check" else ("test",):
                    flags = ("--", "-D", "warnings") if action == "clippy" else ()
                    self.cargo(
                        manager,
                        request,
                        action,
                        "--locked",
                        "--profile",
                        request.cargo_profile,
                        *selector,
                        "-p",
                        package,
                        *variant,
                        *flags,
                    )

    def execute(self, request: Request, names: tuple[str, ...]) -> None:
        if request.action == "clean":
            self.clean(request)
            return
        manager = self.invocation_manager()
        if request.action == "rebuild":
            manager.validate_snapshot()
            self.environment(request, manager)
            for cargo_tool in self.cargo_tools(manager, request, names):
                manager.require_cargo_tool(cargo_tool)
            self.clean(request)
        if request.action == "doctor":
            return
        if request.action == "fetch":
            self.cargo(manager, request, "fetch", "--locked")
        if self.prepare_assets and request.action in {
            "build",
            "rebuild",
            "check",
            "test",
            "dev",
            "fetch",
        }:
            self.prepare_assets(request, names)
        if request.action in {"check", "test"}:
            self.validate_code(manager, request, names)
        elif request.action in {"build", "rebuild"}:
            self.build(manager, request, names)
        elif request.action == "dev":
            target = self.targets[names[0]]
            if target.kind != "cargo":
                self.dx(manager, request, target, "serve")
                return
            self.build(manager, request, names)
        if request.action in {"run", "dev"}:
            launch_run(self.resolve_run(request, names[0], manager=manager))
