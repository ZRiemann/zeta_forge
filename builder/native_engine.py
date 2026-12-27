"""Execute Forge native plans and own staging before publication."""

from __future__ import annotations

import tempfile
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Iterator, Mapping, Protocol, cast

from zeta_forge import native_artifacts, native_publish
from zeta_forge.build_contract import Request
from zeta_forge.build_log import log
from zeta_forge.build_ops import destdir_path, remove_generated, validate_generated_path
from zeta_forge.cmake_builder import CMakeProjectBuilder, CommonBuildArgs
from zeta_forge.config import RepoConfig, load_repo_config
from zeta_forge.native_transaction import locked_prefix
from zeta_forge.process import require_command
from zeta_forge.state_io import writer_lock

from builder.native_plan import NativePlan, TargetSpec, plan_native, staging_directory


class NativeBuilder(Protocol):
    conan_root: Path
    repo_config: RepoConfig

    @property
    def source_dir(self) -> Path: ...

    def validate(self) -> None: ...


class ConanPackageBuilder(NativeBuilder, Protocol):
    def run_conan(self) -> None: ...
    def install(self, *, prefix: Path | None = None) -> None: ...


def stage_source(
    builder: NativeBuilder, plan: NativePlan, stage: Path, work: Path,
) -> tuple[Path, Path, Path | None]:
    source_builder = cast(CMakeProjectBuilder, builder)
    destination = work / "destdir"
    candidate = destdir_path(destination, stage)
    source_builder.build(jobs=plan.jobs)
    source_builder.install(prefix=stage, destdir=destination)
    return candidate, source_builder.source_dir, None


def stage_conan_packages(
    builder: NativeBuilder, plan: NativePlan, stage: Path, work: Path,
) -> tuple[Path, Path, Path | None]:
    package_builder = cast(ConanPackageBuilder, builder)
    candidate = work / "candidate"
    package_builder.run_conan()
    package_builder.install(prefix=candidate)
    return candidate, plan.root, builder.repo_config.source_dir("ZETA_RAPIDJSON_SRC_DIR")


@dataclass(frozen=True)
class NativeTarget:
    spec: TargetSpec
    builder: Callable[..., NativeBuilder]
    stage: Callable[[NativeBuilder, NativePlan, Path, Path], tuple[Path, Path, Path | None]] = stage_source
    description: str = "Native library"


@dataclass(frozen=True)
class NativeOptions:
    refresh_conan_lock: bool

    @classmethod
    def from_request(cls, request: Request) -> NativeOptions:
        return cls(bool(getattr(request.options, "refresh_conan_lock", False)))


class NativeEngine:
    def __init__(
        self, script_path: Path, registrations: tuple[NativeTarget, ...], *, config: RepoConfig | None = None,
    ) -> None:
        self.root = script_path.resolve().parent
        self.config = config if config is not None else load_repo_config(script_path)
        self.targets = tuple(registration.spec for registration in registrations)
        self.registrations = {registration.spec.name: registration for registration in registrations}

    def plan(self, request: Request, names: tuple[str, ...]) -> NativePlan:
        return plan_native(request, names, self.root, self.config.layout(request.cmake_profile).prefix, targets=self.targets)

    def staging(self, request: Request, name: str) -> Path:
        return staging_directory(self.root, request.profile, name)

    def build_stamp(self, request: Request, name: str) -> Path:
        return self.staging(request, name) / native_artifacts.RECEIPT_NAME

    def require_built(self, request: Request, name: str) -> dict:
        try:
            return native_artifacts.require_receipt(
                self.staging(request, name), name, request.profile
            )
        except (OSError, RuntimeError) as error:
            raise RuntimeError(
                f"{name} has no valid {request.profile} build; "
                f"run ./zbuild.py build {name} --profile {request.profile} first. {error}"
            ) from error

    @contextmanager
    def stage_locks(self, profile: str, names: tuple[str, ...]) -> Iterator[None]:
        with ExitStack() as locks:
            for name in sorted(set(names)):
                path = self.root / "build" / "native-locks" / profile / f"{name}.lock"
                validate_generated_path(path, self.root)
                locks.enter_context(writer_lock(path))
            yield

    def stage_build(self, request: Request, plan: NativePlan, name: str) -> None:
        stage = plan.staging(name)
        validate_generated_path(stage, plan.root)
        self.build_stamp(request, name).unlink(missing_ok=True)
        registration = self.registrations[name]
        builder = self.builder(request, name)
        stage.parent.mkdir(parents=True, exist_ok=True)
        prerequisite_receipts = {
            prerequisite: self.require_built(request, prerequisite)
            for prerequisite in registration.spec.prerequisites
        }
        dependencies = {name: receipt["artifact_id"] for name, receipt in prerequisite_receipts.items()}
        with tempfile.TemporaryDirectory(dir=stage.parent, prefix=f".{name}-") as directory:
            work = Path(directory)
            candidate, source, rapidjson = registration.stage(builder, plan, stage, work)
            conan = native_artifacts.conan_identity(
                self.config.forge_root, name, plan.profile, builder.conan_root
            ) if name in plan.conan_scope else None
            if conan:
                native_artifacts.verify_shared_tls(name, plan.profile, conan["graph"], prerequisite_receipts.get("deps"))
            references = native_artifacts.external_references(
                candidate, name, conan, rapidjson
            )
            receipt = native_artifacts.make_receipt(
                candidate, name, plan.profile,
                sources=self._source_identities(source), conan=conan,
                references=references, dependencies=dependencies,
            )
            native_artifacts.promote(candidate, stage, work / "old-stage", receipt)
            log("I", f"staged target={name} profile={plan.profile} build={receipt['build_id'][:12]}")

    def _source_identities(self, source: Path) -> list[dict]:
        sources = [native_artifacts.source_identity(self.root, self.config.env)]
        if source != self.root:
            sources.append(native_artifacts.source_identity(source, self.config.env))
        return sources

    def builder(self, request: Request, name: str) -> NativeBuilder:
        prefix = self.staging(request, name)
        registration = self.registrations[name]
        deps = self.staging(request, "deps") if "deps" in registration.spec.prerequisites else None
        return registration.builder(
            script_path=self.root / "builder" / name / "project.py",
            repo_config=self.config,
            args=CommonBuildArgs(
                request.cmake_profile,
                stage_prefix=prefix,
                deps_stage=deps,
                jobs=request.jobs,
                refresh_conan_lock=NativeOptions.from_request(request).refresh_conan_lock,
            ),
        )

    def validate_request(self, request: Request, names: tuple[str, ...]) -> None:
        self.plan(request, names)

    def describe(self, request: Request, names: tuple[str, ...]) -> Mapping[str, object]:
        plan = self.plan(request, names)
        description = dict(
            order=plan.order,
            native_profile=plan.native_profile,
            build_dirs=[str(plan.build_directory(name)) for name in plan.order],
            staging={name: str(plan.staging(name)) for name in plan.order},
            install_prefix=str(plan.install_prefix) if plan.install_prefix is not None else None,
            publication_prefix=str(self.config.layout(plan.native_profile).prefix),
            clean_scope=list(plan.clean_scope),
        )
        if NativeOptions.from_request(request).refresh_conan_lock:
            description["refresh_conan_lock"] = plan.conan_scope
        return description

    def preflight(self, request: Request, names: tuple[str, ...]) -> None:
        plan = self.plan(request, names)
        for name in plan.clean_scope:
            validate_generated_path(plan.build_directory(name), plan.root)
            validate_generated_path(plan.staging(name), plan.root)
        if plan.action in {"clean", "install"}:
            return
        require_command("cmake")
        require_command("ninja")
        for name in plan.order:
            self.builder(request, name).validate()
            if name in plan.conan_scope:
                require_command("conan")

    def _publish_plan(self, plan: NativePlan) -> None:
        if plan.install_prefix is None:
            raise ValueError("Publication requires an install plan")
        native_publish.publish_locked(
            plan.install_prefix.resolve(), plan.root,
            tuple((name, plan.profile, plan.staging(name)) for name in plan.publish_scope),
            required_dependencies={
                name: self.registrations[name].spec.prerequisites
                for name in plan.publish_scope
            },
        )

    def prepare_install(self, request: Request, names: tuple[str, ...]) -> None:
        """Refresh shared deps and publish a compatible workspace as one transaction."""
        deps_plan = self.plan(request, ("deps",))
        self.preflight(request, ("deps",))
        # Another build must not replace a stage between planning and publication.
        with (
            self.stage_locks(request.profile, tuple(self.registrations)),
            locked_prefix(self.config.layout(request.cmake_profile).prefix) as prefix,
        ):
            log("I", f"refresh staged deps profile={request.profile}")
            self.stage_build(request, deps_plan, "deps")
            deps = self.require_built(request, "deps")
            affected = native_publish.upgrade_dependents(
                prefix, request.profile, "deps", deps["artifact_id"],
            )
            build_plan = self.plan(request, (*names, "deps", *affected))
            install_plan = self.plan(replace(request, action="install"), build_plan.order)
            log(
                "I", f"prepare profile={request.profile} prefix={prefix} "
                f"publish={' '.join(install_plan.order)} affected={' '.join(affected) or 'none'}",
            )
            self.preflight(request, build_plan.order)
            artifacts = {"deps": deps["artifact_id"]}
            for name in build_plan.order:
                if name == "deps":
                    continue
                expected = {
                    dependency: artifacts[dependency]
                    for dependency in self.registrations[name].spec.prerequisites
                }
                receipt = self._stage_for_preparation(request, build_plan, name, expected)
                artifacts[name] = receipt["artifact_id"]
            self._publish_plan(install_plan)

    def _stage_for_preparation(
        self, request: Request, plan: NativePlan, name: str, dependencies: dict[str, str],
    ) -> dict:
        stage = plan.staging(name)
        if self.build_stamp(request, name).exists():
            try:
                receipt = native_artifacts.require_receipt(stage, name, plan.profile)
            except (OSError, RuntimeError) as error:
                log("I", f"restage target={name} profile={plan.profile}: {error}")
            else:
                if receipt["dependencies"] == dependencies:
                    sources = self._source_identities(self.builder(request, name).source_dir)
                    # A dirty upstream checkout can change while retaining the same commit.
                    if (
                        sources == receipt["sources"]
                        and all(identity["revision"] is not None for identity in sources)
                        and all(identity["dirty"] is False for identity in sources[1:])
                    ):
                        log("I", f"reuse staged target={name} profile={plan.profile}")
                        return receipt
        self.stage_build(request, plan, name)
        return self.require_built(request, name)

    def execute(self, request: Request, names: tuple[str, ...]) -> None:
        plan = self.plan(request, names)
        if plan.install_prefix is not None:
            with self.stage_locks(plan.profile, plan.publish_scope), locked_prefix(plan.install_prefix):
                self._publish_plan(plan)
            return
        with self.stage_locks(plan.profile, (*plan.clean_scope, *plan.build_scope)):
            for name in plan.clean_scope:
                remove_generated(plan.build_directory(name), plan.root)
                remove_generated(plan.staging(name), plan.root)
            for name in plan.build_scope:
                self.stage_build(request, plan, name)
