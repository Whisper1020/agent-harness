"""Trusted, bounded discovery. Only immutable metadata survives registration."""

import hashlib
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

MAX_FILE = 64 * 1024
MAX_HEADER = 8192
Source = Literal["sdk", "explicit", "global", "project", "config"]


class SkillError(ValueError):
    pass


def check_credentials(credentials, *texts):
    if any(key and key in text for key in credentials for text in texts):
        raise SkillError("Skill rejected: contains a configured credential.")


class LoadSkillArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    name: str


class _Header(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$")
    description: str = Field(min_length=1, max_length=1024)
    license: str = ""
    compatibility: str = Field(default="", max_length=500)
    metadata: dict[str, str] = Field(default_factory=dict)
    allowed_tools: str = Field(default="", alias="allowed-tools")


class _Loader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        keys = set()
        for key, _ in node.value:
            if key.tag != "tag:yaml.org,2002:str" or key.value in keys:
                raise SkillError("Duplicate or invalid YAML key.")
            keys.add(key.value)
        return super().construct_mapping(node, deep)


def _parse(raw):
    text = raw.decode("utf-8-sig").replace("\r\n", "\n")
    match = re.match(r"\A---[ \t]*\n(.*?)^---[ \t]*\n", text, re.S | re.M)
    if not match or len(match[1].encode()) > MAX_HEADER:
        raise SkillError("Missing or oversized YAML frontmatter.")
    try:
        depth = 0
        for i, event in enumerate(yaml.parse(match[1], Loader=_Loader)):
            if isinstance(event, yaml.events.CollectionStartEvent):
                depth += 1
            if isinstance(event, yaml.events.CollectionEndEvent):
                depth -= 1
            if (
                i > 512
                or depth > 4
                or getattr(event, "anchor", None)
                or getattr(event, "tag", None)
            ):
                raise SkillError("YAML tags, anchors, aliases or excessive complexity.")
        header = _Header.model_validate(yaml.load(match[1], Loader=_Loader))
    except yaml.YAMLError:
        raise SkillError("Invalid YAML frontmatter.") from None
    except ValidationError as exc:
        error = exc.errors(include_input=False)[0]
        raise SkillError(
            f"Invalid skill field {error['loc']}: {error['msg']}"
        ) from None
    except SkillError:
        raise
    except (ValueError, OverflowError):
        raise SkillError("Invalid YAML scalar.") from None
    body = text[match.end() :]
    if not header.description.strip() or not body.strip() or "\x00" in text:
        raise SkillError(
            "Expected a nonempty description and Markdown body without NUL."
        )
    return header, body


def _check(path, directory):
    info = path.lstat()
    valid = stat.S_ISDIR if directory else stat.S_ISREG
    if (
        not valid(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or not directory
        and info.st_nlink != 1
    ):
        raise SkillError(f"Invalid skill path or link: {path}")
    return info


def _absolute(path):
    path = Path(path).expanduser().absolute()
    if ".." in path.parts or path.resolve(strict=True) != path:
        raise SkillError(f"Aliased skill path or traversal: {path}")
    return path


def _read(path):
    path = _absolute(path)
    _check(path.parent, True)
    info = _check(path, False)
    if path.name != "SKILL.md" or info.st_size > MAX_FILE:
        raise SkillError("Expected SKILL.md up to 64 KiB.")
    with path.open("rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise SkillError("Skill changed during open.")
        raw = stream.read(MAX_FILE + 1)
    if len(raw) > MAX_FILE:
        raise SkillError("Skill exceeds 64 KiB.")
    return raw, (info.st_dev, info.st_ino), hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True, slots=True)
class Skill:
    name: str
    description: str
    file_path: Path
    source: Source
    digest: str
    file_id: tuple[int, int]
    license: str
    compatibility: str
    metadata: tuple[tuple[str, str], ...]
    allowed_tools: str

    @property
    def base_dir(self):
        return self.file_path.parent

    def read(self):
        try:
            raw, identity, digest = _read(self.file_path)
            if identity != self.file_id or digest != self.digest:
                raise SkillError("Skill changed. Rediscover before loading.")
            return _parse(raw)[1]
        except (OSError, UnicodeError, RuntimeError):
            raise SkillError(
                f"Cannot read skill {self.name}. Rediscover before loading."
            ) from None


class SkillRegistry:
    def __init__(self, *, credentials=()):
        self.credentials = credentials
        self._items = {}
        self._ids = set()
        self._paths = set()

    def register(self, path, *, source: Source = "sdk"):
        try:
            path = _absolute(path)
            if path.is_dir():
                path /= "SKILL.md"
            raw, file_id, digest = _read(path)
            check_credentials(self.credentials, str(path), raw.decode("utf-8-sig"))
            header, _ = _parse(raw)
            check_credentials(self.credentials, header.name, header.description)
        except UnicodeError:
            raise SkillError(f"Invalid UTF-8: {path}") from None
        except (OSError, RuntimeError):
            raise SkillError(f"Cannot open skill: {path}") from None
        if header.name != path.parent.name:
            raise SkillError(f"Skill name must match directory: {path.parent.name}")
        if file_id in self._ids or path in self._paths:
            raise SkillError(f"Duplicate skill path: {path}")
        if header.name in self._items:
            raise SkillError(f"Duplicate skill name: {header.name}")
        item = Skill(
            header.name,
            header.description,
            path,
            source,
            digest,
            file_id,
            header.license,
            header.compatibility,
            tuple(header.metadata.items()),
            header.allowed_tools,
        )
        self._items[item.name] = item
        self._ids.add(file_id)
        self._paths.add(path)
        return item

    def discover(self, directory, *, source: Source = "sdk", optional=False):
        try:
            directory = _absolute(directory)
            _check(directory, True)
            staged = SkillRegistry(credentials=self.credentials)
            staged._items = self._items.copy()
            staged._ids = self._ids.copy()
            staged._paths = self._paths.copy()
            candidates = sorted(directory.iterdir(), key=lambda p: p.name)
            for path in candidates:
                if not stat.S_ISREG(path.lstat().st_mode):
                    _check(path, True)
                    if (path / "SKILL.md").exists():
                        staged.register(path, source=source)
            self._items = staged._items
            self._paths = staged._paths
            self._ids = staged._ids
        except (OSError, RuntimeError) as exc:
            if (
                optional
                and isinstance(exc, FileNotFoundError)
                and not Path(directory).exists()
            ):
                return
            raise SkillError(f"Cannot scan skill directory: {directory}") from None

    def select(self, names=None):
        selected = tuple(self._items if names is None else names)
        if len(set(selected)) != len(selected) or any(
            n not in self._items for n in selected
        ):
            raise SkillError("Duplicate or unknown skill in selection.")
        return tuple(self._items[n] for n in selected)
