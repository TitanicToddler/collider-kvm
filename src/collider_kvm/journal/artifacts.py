"""Optional private PNG files, published durably before their metadata commit."""

import hashlib
import os
import re
import tempfile
from io import BytesIO
from pathlib import Path

from PIL import Image

from collider_kvm.contracts import Observation
from collider_kvm.journal.models import ArtifactUnavailable


def validate_png(frame: Observation) -> None:
    try:
        with Image.open(BytesIO(frame.image_png)) as image:
            if image.format != "PNG":
                raise ValueError("image is not PNG")
            image.verify()
        with Image.open(BytesIO(frame.image_png)) as image:
            image.load()
            if image.size != (
                frame.geometry.preview.width,
                frame.geometry.preview.height,
            ):
                raise ValueError("image dimensions disagree with observation")
    except Exception as error:
        raise ArtifactUnavailable("invalid") from error


class ArtifactStore:
    def __init__(self, root: Path) -> None:
        self.root = root

    def save(self, frame: Observation) -> str:
        validate_png(frame)
        digest = hashlib.sha256(frame.image_png).hexdigest()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        parent = os.open(self.root.parent, os.O_RDONLY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
        fd, name = tempfile.mkstemp(prefix=".pending-", dir=self.root)
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(frame.image_png)
                output.flush()
                os.fsync(output.fileno())
            os.replace(name, self.root / f"{digest}.png")
            directory = os.open(self.root, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            Path(name).unlink(missing_ok=True)
        return digest

    def load(self, digest: str | None) -> bytes:
        if digest is None:
            raise ArtifactUnavailable("omitted")
        if re.fullmatch(r"[a-f0-9]{64}", digest) is None:
            raise ArtifactUnavailable("invalid")
        try:
            data = (self.root / f"{digest}.png").read_bytes()
        except FileNotFoundError as error:
            raise ArtifactUnavailable("missing") from error
        if hashlib.sha256(data).hexdigest() != digest:
            raise ArtifactUnavailable("invalid")
        return data
