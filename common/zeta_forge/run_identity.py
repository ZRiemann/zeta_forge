"""Per-executable evidence of a successful build against selected native inputs."""

from dataclasses import dataclass
from pathlib import Path

from .state_io import file_digest, read_json, write_json


@dataclass(frozen=True)
class BuildRecord:
    path: Path
    executable: Path
    inputs: str

    def record_success(self) -> None:
        if not self.executable.is_file():
            raise RuntimeError(f"Build did not produce the expected executable at {self.executable}")
        write_json(self.path, {"inputs": self.inputs, "executable": file_digest(self.executable)})

    def verify(self) -> None:
        hint = f"Rebuild this target before running {self.executable}"
        if not self.path.is_file() or self.path.is_symlink() or not self.executable.is_file():
            raise RuntimeError(f"Built executable or build record is missing. {hint}")
        try:
            identity = read_json(self.path, artifact="executable build record")
        except RuntimeError as error:
            raise RuntimeError(f"{error}. {hint}") from error
        if identity.get("inputs") != self.inputs or identity.get("executable") != file_digest(self.executable):
            raise RuntimeError(f"Native inputs or executable changed. {hint}")
