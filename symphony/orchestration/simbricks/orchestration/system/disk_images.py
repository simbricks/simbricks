# Copyright 2024 Max Planck Institute for Software Systems, and
# National University of Singapore
#
# Permission is hereby granted, free of charge, to any person obtaining
# a copy of this software and associated documentation files (the
# "Software"), to deal in the Software without restriction, including
# without limitation the rights to use, copy, modify, merge, publish,
# distribute, sublicense, and/or sell copies of the Software, and to
# permit persons to whom the Software is furnished to do so, subject to
# the following conditions:
#
# The above copyright notice and this permission notice shall be
# included in all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND,
# EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF
# MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT.
# IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY
# CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT,
# TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE
# SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.

from __future__ import annotations

import abc
import asyncio
import csv
import enum
import hashlib
import io
import os
import pathlib
import re
import shlex
import shutil
import tarfile
import typing as tp
import urllib.request

import typing_extensions as tpe

from simbricks.orchestration.system import image_cache
from simbricks.utils import base as utils_base

if tp.TYPE_CHECKING:
    from simbricks.orchestration.instantiation import base as inst_base
    from simbricks.orchestration.simulation import host as sim_host
    from simbricks.orchestration.system import base as sys_base
    from simbricks.orchestration.system.host import base as sys_host


# Local filesystem paths are taken as str or as anything path-like, e.g. a
# pathlib.Path, and always stored as str.
StrPath: tpe.TypeAlias = str | os.PathLike[str]


class BootArtifact(enum.Enum):
    """A boot file inside a disk image that a simulator needs handed to it separately.

    Simulators that boot a kernel themselves cannot read it out of the image, so the
    image hands it over: QEMU takes the compressed kernel, gem5 the uncompressed ELF.
    The value doubles as the file name.
    """

    VMLINUZ = "vmlinuz"
    INITRD = "initrd"
    VMLINUX = "vmlinux"


def hash_strings(parts: tp.Iterable[str]) -> str:
    """Hash of a list of strings, with the list structure part of what is hashed."""
    digest = hashlib.sha256()
    for part in parts:
        digest.update(str(len(part)).encode())
        digest.update(b":")
        digest.update(part.encode())
    return digest.hexdigest()


def hash_file(handle: tp.IO) -> str:
    digest = hashlib.sha256()
    while chunk := handle.read(1 << 20):
        digest.update(chunk)
    return digest.hexdigest()


def guestfs_env() -> list[str]:
    """Force the direct appliance backend unless one is already chosen.

    'direct' needs no libvirt session. env(1) because commands run without a
    shell, inheriting the executor's environment.
    """
    if os.environ.get("LIBGUESTFS_BACKEND"):
        return []
    return ["env", "LIBGUESTFS_BACKEND=direct"]


def version_key(value: str) -> list[tuple[int, object]]:
    """Sort key comparing digit runs numerically, so -100 beats -99."""
    return [
        (0, int(part)) if part.isdigit() else (1, part)
        for part in re.split(r"(\d+)", value)
        if part
    ]


_GUESTFS_HINT = (
    "extracting boot artifacts needs libguestfs-tools and qemu-utils installed on the runner"
)

# Where in the guest the debug kernel's uncompressed ELF lives.
VMLINUX_DIR = "/usr/lib/debug/boot"


class DiskImage(utils_base.IdObj):
    def __init__(self, system: sys_base.System) -> None:
        super().__init__()
        system._add_disk_image(self)
        self.needs_copy = True

    @abc.abstractmethod
    def available_formats(self) -> list[str]:
        return []

    @abc.abstractmethod
    def path(self, inst: inst_base.Instantiation, format: str) -> str:
        raise Exception("must be overwritten")

    def content_hash(self, inst: inst_base.Instantiation) -> str:
        """Identity of what this image holds, for reusing a build across runs.

        Two images with the same hash are interchangeable. Raising is the right
        answer for an image that is built fresh for every run.
        """
        raise RuntimeError(f"{self.__class__.__name__} has no content hash, so it cannot be cached")

    @staticmethod
    def file_identity(path: str) -> str:
        """Cheap stand-in for hashing a whole disk image, which is far too big.

        Catches the file being replaced or rewritten, which is what matters for
        an image someone drops into place.
        """
        stat = pathlib.Path(path).stat()
        return f"{path}:{stat.st_size}:{stat.st_mtime_ns}"

    @staticmethod
    def assert_is_file(path: str) -> None:
        if not pathlib.Path(path).is_file():
            raise Exception(f"path={path} must be a file")

    async def boot_artifacts(
        self, inst: inst_base.Instantiation, kinds: list[BootArtifact]
    ) -> dict[BootArtifact, str]:
        """Boot files from inside this image, as paths keyed by kind. Only successfully retrieved
        boot artifacts are returned. Simulators later check if boot artifact is actually available.

        Simulators ask for every kind at once, so an image that has to extract them
        only pays for that once.
        """
        return {}

    async def _prepare_format(self, inst: inst_base.Instantiation, format: str) -> None:
        pass

    # Determining the format should actually happen in the simulator, since it is the choice of the
    # host simulator what disk image format it wants to use. The choice in the simulator is
    # constrained by the supported formats of the disk image. This also allows the simulator to
    # implement a simulator specific strategy to pick the format (e.g. a format precedence).
    def find_format(self, host: sim_host.HostSim) -> str:
        # Find first supported disk image format in order of simulator pref.
        format = None
        av_fmt = self.available_formats()
        for f in host.supported_image_formats():
            if f in av_fmt:
                format = f
                break

        if format is None:
            raise Exception("No supported image format found")

        return format

    # It is a bit ugly that we use HostSim here. This method should directly get the needed format,
    # so that it can prepare it. See also comment on find_format above.
    async def prepare(self, inst: inst_base.Instantiation, host: sys_host.Host) -> None:
        sim = inst.find_sim_by_spec(host)
        # A system host should be simulated by a HostSim. We assume this here.
        sim = tp.cast("sim_host.HostSim", sim)
        format = self.find_format(sim)

        await self._prepare_format(inst, format)

    def toJSON(self) -> dict:
        json_obj = super().toJSON()
        json_obj["needs_copy"] = self.needs_copy
        return json_obj

    @classmethod
    def fromJSON(cls, system: sys_base.System, json_obj: dict) -> tpe.Self:
        instance = super().fromJSON(json_obj)
        instance.needs_copy = utils_base.get_json_attr_top(json_obj, "needs_copy")
        return instance

    def add_host(self, host: sys_host.Host) -> None:
        pass


class DummyDiskImage(DiskImage):
    """Stand-in for a disk image whose class could not be imported.

    Usually the package providing it is not installed here, so it keeps what it
    stood in for and says so when something needs the image.
    """

    # Class attributes, not set in __init__: instances only ever come from
    # fromJSON, which builds them with __new__ and never runs __init__.
    orig_type: str | None = None
    orig_module: str | None = None

    def _unavailable(self, what: str) -> RuntimeError:
        if self.orig_module is None:
            return RuntimeError(f"cannot call abstract method '{what}' of DummyDiskImage")
        return RuntimeError(
            f"disk image '{self.orig_type}' is unavailable here: could not import"
            f" '{self.orig_module}'. Install the package providing it on this runner."
        )

    def available_formats(self) -> list[str]:
        raise self._unavailable("available_formats")

    def path(self, inst: inst_base.Instantiation, format: str) -> str:
        raise self._unavailable("path")

    async def boot_artifacts(
        self, inst: inst_base.Instantiation, kinds: list[BootArtifact]
    ) -> dict[BootArtifact, str]:
        raise self._unavailable("boot_artifacts")

    @classmethod
    def fromJSON(cls, system: sys_base.System, json_obj: dict) -> tpe.Self:
        instance = super().fromJSON(system, json_obj)
        instance._is_dummy = True
        instance.orig_type = utils_base.get_json_attr_top_or_none(json_obj, "type")
        instance.orig_module = utils_base.get_json_attr_top_or_none(json_obj, "module")
        return instance


# Disk image where user just provides a path
class ExternalDiskImage(DiskImage):
    def __init__(self, system: sys_base.System, path: StrPath, boot_dir: str | None = None) -> None:
        super().__init__(system)
        self._path = os.fspath(path)
        # Prebuilt boot artifacts, named after the BootArtifact values. Without it the
        # image cannot serve boot_artifacts(): extracting them needs tooling core does
        # not depend on.
        self.boot_dir: str | None = boot_dir
        self.formats = ["raw", "qcow2"]

    def available_formats(self) -> list[str]:
        return self.formats

    def path(self, inst: inst_base.Instantiation, format: str) -> str:
        path = inst.env.work_dir_or_abs(self._path)
        DiskImage.assert_is_file(path)
        return path

    def content_hash(self, inst: inst_base.Instantiation) -> str:
        return hash_strings(["external", DiskImage.file_identity(self.path(inst, ""))])

    async def boot_artifacts(
        self, inst: inst_base.Instantiation, kinds: list[BootArtifact]
    ) -> dict[BootArtifact, str]:
        if not kinds or self.boot_dir is None:
            return {}
        boot_dir = pathlib.Path(inst.env.work_dir_or_abs(self.boot_dir))
        artifacts = {}
        for kind in kinds:
            path = boot_dir / kind.value
            if path.is_file():
                artifacts[kind] = path.as_posix()
        return artifacts

    def toJSON(self) -> dict:
        json_obj = super().toJSON()
        json_obj["path"] = self._path
        json_obj["boot_dir"] = self.boot_dir
        json_obj["formats"] = self.formats
        return json_obj

    @classmethod
    def fromJSON(cls, system: sys_base.System, json_obj: dict) -> tpe.Self:
        instance = super().fromJSON(system, json_obj)
        instance._path = utils_base.get_json_attr_top(json_obj, "path")
        instance.boot_dir = utils_base.get_json_attr_top_or_none(json_obj, "boot_dir")
        instance.formats = utils_base.get_json_attr_top(json_obj, "formats")
        return instance


class ExternalDiskImageArtifact(ExternalDiskImage, utils_base.InputArtifactSource):
    """A disk image on the submitting machine, shipped to the runner with the run.

    For a base image small enough to travel inside the run event, which is how
    input artifacts are carried. Anything sizeable belongs in an HttpDiskImage
    or in the runner's global input directory.
    """

    def __init__(self, system: sys_base.System, path: StrPath, boot_dir: str | None = None) -> None:
        super().__init__(system, pathlib.Path(path).resolve().as_posix(), boot_dir)
        # Name it has inside the artifact, which is currently packed flat
        self.artifact_file_name: str = pathlib.PurePath(self._path).name

    def input_artifact_files(self) -> list[str]:
        return [self._path]

    def path(self, inst: inst_base.Instantiation, format: str) -> str:
        shipped = pathlib.Path(inst.env.input_artifacts_dir(), self.artifact_file_name)
        if shipped.exists():
            return shipped.as_posix()
        # A local run builds no input artifact: the image is where it was picked up.
        return super().path(inst, format)

    def content_hash(self, inst: inst_base.Instantiation) -> str:
        # By content rather than the usual size and mtime: this arrives unpacked
        # afresh for every run, so its path and timestamps say nothing about
        # whether it is the same image as last time.
        with open(self.path(inst, ""), "rb") as handle:
            return hash_strings(["external-artifact", hash_file(handle)])

    def toJSON(self) -> dict:
        json_obj = super().toJSON()
        json_obj["artifact_file_name"] = self.artifact_file_name
        return json_obj

    @classmethod
    def fromJSON(cls, system: sys_base.System, json_obj: dict) -> tpe.Self:
        instance = super().fromJSON(system, json_obj)
        instance.artifact_file_name = utils_base.get_json_attr_top(json_obj, "artifact_file_name")
        return instance


# Abstract base class for dynamically generated images
class DynamicDiskImage(DiskImage):
    def __init__(self, system: sys_base.System) -> None:
        super().__init__(system)
        self.virt_ls_exec = "virt-ls"
        """Lists /boot in the built image to find the kernel version its boot
        artifacts are named after."""
        self.virt_copy_out_exec = "virt-copy-out"
        """Copies the boot artifacts out of the built image."""
        self.boot_artifact_paths: dict[BootArtifact, str] = {}
        """Boot artifacts supplied as files on the runner, by kind, overriding
        whatever the image itself would give. Not stored in the cache."""

    def path(self, inst: inst_base.Instantiation, format: str) -> str:
        return inst.env.dynamic_img_path(self, format)

    async def boot_artifacts(
        self, inst: inst_base.Instantiation, kinds: list[BootArtifact]
    ) -> dict[BootArtifact, str]:
        """Boot files for this image, from the cache when a previous run put them
        there. That is what makes them survive a cache hit, where no build runs
        and a backend that collects them while building never gets the chance.

        Each kind is looked for in that order: boot_artifact_paths, then the
        cache, then _produce_boot_artifacts.
        """
        if not kinds:
            return {}
        out_dir = pathlib.Path(inst.env.img_dir(f"boot.{self.id()}"))
        out_dir.mkdir(parents=True, exist_ok=True)

        def collected() -> dict[BootArtifact, str]:
            return {
                k: (out_dir / k.value).as_posix() for k in kinds if (out_dir / k.value).is_file()
            }

        async with inst.prepare_lock(out_dir.as_posix()):
            wanted = [k for k in kinds if not (out_dir / k.value).is_file()]
            self._take_given_boot_artifacts(inst, wanted, out_dir)
            if not wanted:
                return collected()

            cache = image_cache.for_instantiation(inst)
            if cache is None:
                await self._produce_boot_artifacts(inst, wanted, out_dir)
                return collected()

            digest = self.content_hash(inst)
            # Under the entry's lock: a sweep in another run may be evicting,
            # and it leaves alone whatever is held.
            async with cache.locked(digest):
                for kind in list(wanted):
                    cached = cache.boot_artifact(digest, kind.value)
                    if cached is not None and cache.take_out(
                        cached, (out_dir / kind.value).as_posix()
                    ):
                        wanted.remove(kind)
                if wanted:
                    await self._produce_boot_artifacts(inst, wanted, out_dir)
                for kind in kinds:
                    if kind in self.boot_artifact_paths:
                        # Do not cache explicitly overridden boot artifacts
                        continue
                    # Also for the ones the build itself collected, which is how
                    # a backend that only gets them while building survives a hit.
                    if (out_dir / kind.value).is_file() and cache.boot_artifact(
                        digest, kind.value
                    ) is None:
                        cache.store_boot_artifact(
                            digest, kind.value, (out_dir / kind.value).as_posix()
                        )
                cache.used(digest)

        return collected()

    def _take_given_boot_artifacts(
        self,
        inst: inst_base.Instantiation,
        wanted: list[BootArtifact],
        out_dir: pathlib.Path,
    ) -> None:
        """Copy in what boot_artifact_paths supplies, dropping those kinds from
        @wanted so nothing goes on to look them up anywhere else.
        """
        for kind in list(wanted):
            given = self.boot_artifact_paths.get(kind)
            if given is None:
                continue
            path = pathlib.Path(inst.env.work_dir_or_abs(given))
            if not path.is_file():
                raise RuntimeError(
                    f"{type(self).__name__}-{self.id()}: boot artifact '{kind.value}' was given"
                    f" as '{given}', which is not a file"
                )
            shutil.copyfile(path, out_dir / kind.value)
            wanted.remove(kind)

    def _built_image(self, inst: inst_base.Instantiation) -> str:
        for format in self.available_formats():
            path = self.path(inst, format)
            if pathlib.Path(path).is_file():
                return path
        raise RuntimeError(f"{type(self).__name__}-{self.id()}: image has not been built yet")

    async def _list_boot_files(self, image: str) -> set[str]:
        """Guest paths of the regular files under /boot and VMLINUX_DIR."""
        cmd = guestfs_env() + [
            utils_base.require_exec(self.virt_ls_exec, _GUESTFS_HINT),
            "-a",
            image,
            "--csv",
            "-lR",
            "/boot",
            VMLINUX_DIR,
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        stdout, stderr = await proc.communicate()
        files: set[str] = set()
        dirs: set[str] = set()
        # Rows are type, mode, size, path and, for a symlink, its target.
        for row in csv.reader(io.StringIO(stdout.decode(errors="replace"))):
            if len(row) < 4:
                continue
            if row[0] == "-":
                files.add(row[3])
            elif row[0] == "d":
                dirs.add(row[3])
        # Require that at least /boot is in the image
        if "/boot" not in dirs:
            raise RuntimeError(
                f"could not list /boot in '{image}': {stderr.decode(errors='replace')}"
            )
        return files

    async def _produce_boot_artifacts(
        self,
        inst: inst_base.Instantiation,
        kinds: list[BootArtifact],
        out_dir: pathlib.Path,
    ) -> None:
        """Extract the boot artifacts from the built image with libguestfs.

        Subclasses that get them another way -- collected while building, or
        shipped alongside the image -- override this.
        """
        image = self._built_image(inst)
        files = await self._list_boot_files(image)
        # Every kind is named after the newest kernel, found by its vmlinuz.
        versions = sorted(
            (
                path.name[len("vmlinuz-") :]
                for path in map(pathlib.PurePosixPath, files)
                if path.parent == pathlib.PurePosixPath("/boot")
                and path.name.startswith("vmlinuz-")
            ),
            key=version_key,
        )
        if not versions:
            await inst.command_executor.msg_warning(
                f"{type(self).__name__}-{self.id()}: no /boot/vmlinuz-* in '{image}', so no"
                " boot artifacts can be extracted from it"
            )
            return
        version = versions[-1]
        # What each kind is called inside the guest.
        guest_names = {
            BootArtifact.VMLINUZ: f"/boot/vmlinuz-{version}",
            BootArtifact.INITRD: f"/boot/initrd.img-{version}",
            BootArtifact.VMLINUX: f"{VMLINUX_DIR}/vmlinux-{version}",
        }

        available_kinds = []
        for k in kinds:
            if guest_names[k] in files:
                available_kinds.append(k)
            else:
                await inst.command_executor.msg_info(
                    f"INFO: could not extract {k.value} boot artifact {guest_names[k]}"
                )
        kinds = available_kinds
        if not kinds:
            return

        # One copy-out for all: the appliance boot is the cost, not the number
        # of files.
        cmd = guestfs_env() + [
            utils_base.require_exec(self.virt_copy_out_exec, _GUESTFS_HINT),
            "-a",
            image,
        ]
        cmd += [guest_names[k] for k in kinds]
        cmd += [out_dir.as_posix()]
        await inst.command_executor.exec_prepare_cmds([shlex.join(cmd)])
        for kind in kinds:
            src = out_dir / pathlib.PurePosixPath(guest_names[kind]).name
            if not src.is_file():
                continue
            src.rename(out_dir / kind.value)

    @abc.abstractmethod
    async def _prepare_format(self, inst: inst_base.Instantiation, format: str) -> None:
        pass

    def toJSON(self) -> dict:
        json_obj = super().toJSON()
        json_obj["virt_ls_exec"] = self.virt_ls_exec
        json_obj["virt_copy_out_exec"] = self.virt_copy_out_exec
        json_obj["boot_artifact_paths"] = {
            kind.value: path for kind, path in self.boot_artifact_paths.items()
        }
        return json_obj

    @classmethod
    def fromJSON(cls, system: sys_base.System, json_obj: dict) -> tpe.Self:
        instance = super().fromJSON(system, json_obj)
        instance.virt_ls_exec = utils_base.get_json_attr_top(json_obj, "virt_ls_exec")
        instance.virt_copy_out_exec = utils_base.get_json_attr_top(json_obj, "virt_copy_out_exec")
        instance.boot_artifact_paths = {
            BootArtifact(kind): path
            for kind, path in utils_base.get_json_attr_top(json_obj, "boot_artifact_paths").items()
        }
        return instance


class FileDiskImage(DynamicDiskImage):
    """An image already on the runner, at a path the user gives.

    Given the same way as an ExternalDiskImage and treated the opposite way:
    that one is a black box, handed to the simulator as it is, while this one is
    a DynamicDiskImage, so its boot artifacts are extracted from the image and
    cached like any other. Reach for ExternalDiskImage when an image should be
    left alone, and for this when it should not.
    """

    def __init__(self, system: sys_base.System, path: StrPath) -> None:
        super().__init__(system)
        self._path = os.fspath(path)
        self.formats = ["raw", "qcow2"]

    def available_formats(self) -> list[str]:
        return self.formats

    def path(self, inst: inst_base.Instantiation, format: str) -> str:
        # Not the dynamic_img_path a built image gets: this one is wherever it
        # was put, whatever format a simulator asks for.
        path = inst.env.work_dir_or_abs(self._path)
        DiskImage.assert_is_file(path)
        return path

    def content_hash(self, inst: inst_base.Instantiation) -> str:
        return hash_strings(["file", DiskImage.file_identity(self.path(inst, ""))])

    async def _prepare_format(self, inst: inst_base.Instantiation, format: str) -> None:
        # Nothing to produce, so this only checks the image is there
        self.path(inst, format)

    def toJSON(self) -> dict:
        json_obj = super().toJSON()
        json_obj["path"] = self._path
        json_obj["formats"] = self.formats
        return json_obj

    @classmethod
    def fromJSON(cls, system: sys_base.System, json_obj: dict) -> tpe.Self:
        instance = super().fromJSON(system, json_obj)
        instance._path = utils_base.get_json_attr_top(json_obj, "path")
        instance.formats = utils_base.get_json_attr_top(json_obj, "formats")
        return instance


class FileDiskImageArtifact(FileDiskImage, utils_base.InputArtifactSource):
    """A disk image on the submitting machine, shipped to the runner with the run.

    To ExternalDiskImageArtifact what FileDiskImage is to ExternalDiskImage: the
    same way in, but its boot artifacts are extracted from the image rather than
    having to be supplied.
    """

    def __init__(self, system: sys_base.System, path: StrPath) -> None:
        super().__init__(system, pathlib.Path(path).resolve().as_posix())
        # Name it has inside the artifact, which is currently packed flat
        self.artifact_file_name: str = pathlib.PurePath(self._path).name

    def input_artifact_files(self) -> list[str]:
        return [self._path]

    def path(self, inst: inst_base.Instantiation, format: str) -> str:
        shipped = pathlib.Path(inst.env.input_artifacts_dir(), self.artifact_file_name)
        if shipped.exists():
            return shipped.as_posix()
        # A local run builds no input artifact: the image is where it was picked up.
        return super().path(inst, format)

    def content_hash(self, inst: inst_base.Instantiation) -> str:
        # By content rather than the usual size and mtime: this arrives unpacked
        # afresh for every run, so its path and timestamps say nothing about
        # whether it is the same image as last time.
        with open(self.path(inst, ""), "rb") as handle:
            return hash_strings(["file-artifact", hash_file(handle)])

    def toJSON(self) -> dict:
        json_obj = super().toJSON()
        json_obj["artifact_file_name"] = self.artifact_file_name
        return json_obj

    @classmethod
    def fromJSON(cls, system: sys_base.System, json_obj: dict) -> tpe.Self:
        instance = super().fromJSON(system, json_obj)
        instance.artifact_file_name = utils_base.get_json_attr_top(json_obj, "artifact_file_name")
        return instance


class HttpDiskImage(DynamicDiskImage):
    """A base image the runner downloads, rather than one it already has.

    The download is cached like a build is, so a run pays for it once per URL
    and checksum however many runs use it.
    """

    def __init__(
        self,
        system: sys_base.System,
        url: str,
        checksum: str | None = None,
        format: str = "qcow2",
        qemu_img_exec: str = "qemu-img",
    ) -> None:
        super().__init__(system)
        self.url = url
        # "sha256:..." or any algorithm hashlib knows. None downloads whatever is
        # served now and reuses it for as long as the URL is unchanged.
        self.checksum = checksum
        # What the URL serves, which is not necessarily what a run is given: see
        # _fetch_as.
        self.format = format
        self.qemu_img_exec = qemu_img_exec

    def available_formats(self) -> list[str]:
        # qcow2 whatever is served, because that is the one a delta can be built
        # on and the one the cache keeps.
        if self.format == image_cache.FORMAT:
            return [image_cache.FORMAT]
        return [self.format, image_cache.FORMAT]

    def content_hash(self, inst: inst_base.Instantiation) -> str:
        return hash_strings(["http", self.url, self.checksum or ""])

    def _fetch(self, out: str) -> None:
        """Download to @out, hashing on the way through. Runs in a thread."""
        algorithm, _, expected = (self.checksum or "").partition(":")
        if self.checksum and not expected:
            algorithm, expected = "sha256", algorithm
        digest = hashlib.new(algorithm) if self.checksum else None

        partial = f"{out}.partial"
        with urllib.request.urlopen(self.url) as response, open(partial, "wb") as target:
            while chunk := response.read(1 << 20):
                target.write(chunk)
                if digest is not None:
                    digest.update(chunk)

        if digest is not None and digest.hexdigest() != expected.lower():
            pathlib.Path(partial).unlink(missing_ok=True)
            raise RuntimeError(
                f"'{self.url}' does not have the expected {algorithm} checksum:"
                f" got {digest.hexdigest()}, expected {expected.lower()}"
            )
        # Only now is it a whole image, and only now does it get the real name.
        pathlib.Path(partial).rename(out)

    def _converts_to(self, format: str, compression: str) -> bool:
        """Whether what is served has to be put through qemu-img to be what the
        run asked for."""
        if format != self.format:
            return True
        # Recompressing costs one pass and is repaid on every read: a cloud
        # image is typically served as zlib compressed qcow2, the slowest thing
        # there is to read back. "none" asks for no effort spent, so what was
        # served is kept as it is.
        return format == image_cache.FORMAT and compression != image_cache.NO_COMPRESSION

    async def _convert(
        self, inst: inst_base.Instantiation, source: str, out: str, format: str, compression: str
    ) -> None:
        if shutil.which(self.qemu_img_exec) is None:
            raise RuntimeError(
                f"'{self.qemu_img_exec}' is not on PATH, and it is needed to put"
                f" '{self.url}' into {format}. Install it, or run with"
                " --image-cache-compression none to use what the URL serves as it is"
            )
        cmd = [self.qemu_img_exec, "convert", "-q", "-O", format]
        if format == image_cache.FORMAT and compression != image_cache.NO_COMPRESSION:
            cmd += ["-c", "-o", f"compression_type={compression}"]
        partial = f"{out}.partial"
        cmd += [source, partial]
        await inst.command_executor.exec_prepare_cmds([shlex.join(cmd)])
        pathlib.Path(partial).rename(out)

    async def _fetch_as(
        self, inst: inst_base.Instantiation, format: str, compression: str, out: str
    ) -> None:
        """Download, and put it in @format on the way in when that is not what
        the URL serves."""
        if not self._converts_to(format, compression):
            await inst.command_executor.msg_info(f"Downloading disk image from {self.url}")
            await asyncio.to_thread(self._fetch, out)
            return
        # Checked against the checksum as served, before anything rewrites it.
        served = f"{out}.served"
        try:
            await inst.command_executor.msg_info(
                f"Downloading and converting disk image from {self.url}"
            )
            await asyncio.to_thread(self._fetch, served)
            await self._convert(inst, served, out, format, compression)
        finally:
            pathlib.Path(served).unlink(missing_ok=True)

    async def _prepare_format(self, inst: inst_base.Instantiation, format: str) -> None:
        if format not in self.available_formats():
            raise RuntimeError(
                f"'{self.url}' is a {self.format} image, and nothing here converts it to"
                f" {format}. Build a layered image on it to get another format."
            )
        out = self.path(inst, format)
        async with inst.prepare_lock(out):
            if pathlib.Path(out).is_file():
                return
            compression = image_cache.compression(inst.env.image_cache_compression())
            cache = image_cache.for_instantiation(inst)
            if cache is None:
                await self._fetch_as(inst, format, compression, out)
                return

            digest = self.content_hash(inst)
            # Named for what is stored, not for what the URL serves: the two are
            # no longer the same thing.
            name = f"image.{format}"
            # Held across the download, so a second run waits for this one
            # instead of fetching the same thing again.
            async with cache.locked(digest):
                cached = cache.file(digest, name)
                if cached is None or not cache.take_out(cached, out):
                    await self._fetch_as(inst, format, compression, out)
                    cache.store_file(digest, name, out)
                cache.used(digest)

            limit = inst.env.image_cache_size()
            if limit is not None:
                cache.evict(limit)

    def toJSON(self) -> dict:
        json_obj = super().toJSON()
        json_obj["url"] = self.url
        json_obj["checksum"] = self.checksum
        json_obj["format"] = self.format
        json_obj["qemu_img_exec"] = self.qemu_img_exec
        return json_obj

    @classmethod
    def fromJSON(cls, system: sys_base.System, json_obj: dict) -> tpe.Self:
        instance = super().fromJSON(system, json_obj)
        instance.url = utils_base.get_json_attr_top(json_obj, "url")
        instance.checksum = utils_base.get_json_attr_top_or_none(json_obj, "checksum")
        instance.format = utils_base.get_json_attr_top(json_obj, "format")
        instance.qemu_img_exec = utils_base.get_json_attr_top(json_obj, "qemu_img_exec")
        return instance


class DistroDiskImage(HttpDiskImage):
    """An image from the SimBricks image registry, which the runner downloads.

    Images are published as packages under ``<BASE_URL>/<name>/<version>``, holding
    the image itself as ``<name>`` and its sha256 next to it as ``<name>.sha256``.
    """

    BASE_URL = "https://disk-images.simbricks.io"

    def __init__(
        self,
        system: sys_base.System,
        image_name: str,
        image_version: str,
        format: str = "qcow2",
        qemu_img_exec: str = "qemu-img",
    ) -> None:
        super().__init__(
            system,
            url=f"{self.package_url(image_name, image_version)}/{image_name}",
            # Not known until the package is fetched: see _resolve_checksum.
            checksum=None,
            format=format,
            qemu_img_exec=qemu_img_exec,
        )
        self.image_name = image_name
        self.image_version = image_version

    @classmethod
    def package_url(cls, image_name: str, image_version: str) -> str:
        return f"{cls.BASE_URL}/{image_name}/{image_version}"

    def _checksum_url(self) -> str:
        return f"{self.package_url(self.image_name, self.image_version)}/{self.image_name}.sha256"

    def _resolve_checksum(self) -> None:
        """Fetch the package's sha256, once. Runs in the download's thread."""
        if self.checksum is not None:
            return
        url = self._checksum_url()
        with urllib.request.urlopen(url) as response:
            # Whatever sha256sum wrote: "<hex>  <file name>", or just the hex.
            content = response.read(1 << 12).decode(errors="replace")
        parts = content.split()
        digest = parts[0].lower() if parts else ""
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise RuntimeError(f"'{url}' does not hold a sha256 digest, but '{content.strip()}'")
        self.checksum = f"sha256:{digest}"

    def _fetch(self, out: str) -> None:
        self._resolve_checksum()
        super()._fetch(out)

    def content_hash(self, inst: inst_base.Instantiation) -> str:
        # The coordinates, not the checksum the base class would use: that one is
        # only known once the image has been downloaded, which is the very thing
        # this hash is meant to save.
        return hash_strings(["distro", self.image_name, self.image_version])

    def toJSON(self) -> dict:
        json_obj = super().toJSON()
        json_obj["image_name"] = self.image_name
        json_obj["image_version"] = self.image_version
        return json_obj

    @classmethod
    def fromJSON(cls, system: sys_base.System, json_obj: dict) -> tpe.Self:
        instance = super().fromJSON(system, json_obj)
        instance.image_name = utils_base.get_json_attr_top(json_obj, "image_name")
        instance.image_version = utils_base.get_json_attr_top(json_obj, "image_version")
        return instance


class Ubuntu2204BaseDiskImage(DistroDiskImage):
    def __init__(self, system: sys_base.System, qemu_img_exec: str = "qemu-img") -> None:
        super().__init__(system, "ubuntu-22.04-base", "1.0.1", "qcow2", qemu_img_exec)


class Ubuntu2404BaseDiskImage(DistroDiskImage):
    def __init__(self, system: sys_base.System, qemu_img_exec: str = "qemu-img") -> None:
        super().__init__(system, "ubuntu-24.04-base", "1.0.1", "qcow2", qemu_img_exec)


class Ubuntu2204CustomKernelDiskImage(DistroDiskImage):
    def __init__(self, system: sys_base.System, qemu_img_exec: str = "qemu-img") -> None:
        super().__init__(system, "ubuntu-22.04-custom-kernel", "1.0.1", "qcow2", qemu_img_exec)


class Ubuntu2404CustomKernelDiskImage(DistroDiskImage):
    def __init__(self, system: sys_base.System, qemu_img_exec: str = "qemu-img") -> None:
        super().__init__(system, "ubuntu-24.04-custom-kernel", "1.0.1", "qcow2", qemu_img_exec)


# Builds the Tar with the commands to run etc.
class LinuxConfigDiskImage(DynamicDiskImage):
    def __init__(self, system: sys_base.System, host: sys_host.BaseLinuxHost):
        super().__init__(system)
        self.host = host
        self.needs_copy = False

    def available_formats(self) -> list[str]:
        return ["raw"]

    async def boot_artifacts(
        self, inst: inst_base.Instantiation, kinds: list[BootArtifact]
    ) -> dict[BootArtifact, str]:
        """The LinuxConfigDiskImage does not provide any boot artifacts, since it is not a bootable
        disk image.
        """
        return {}

    async def _prepare_format(self, inst: inst_base.Instantiation, format: str) -> None:
        path = self.path(inst, format)
        with tarfile.open(path, "w:") as tar:
            for file in self.host.config_files(inst):
                f_i = tarfile.TarInfo(f"guest/{file.file_name}")
                f_i.mode = 0o777
                f = file.IOHandle(inst)
                f.seek(0, io.SEEK_END)
                f_i.size = f.tell()
                f.seek(0, io.SEEK_SET)
                tar.addfile(tarinfo=f_i, fileobj=f)
                f.close()

    def toJSON(self):
        json_obj = super().toJSON()
        json_obj["host"] = self.host.id()
        return json_obj

    @classmethod
    def fromJSON(cls, system: sys_base.System, json_obj: dict) -> tpe.Self:
        instance = super().fromJSON(system, json_obj)
        # NOTE: the host gets set during deserialization of the host, since there is a cyclic
        # dependency between host and this disk image during deserialization
        instance.host = None
        return instance

    def add_host(self, host: sys_host.BaseLinuxHost) -> None:
        if self.host is not None:
            raise RuntimeError("tried to set host of LinuxConfigDiskImage twice")
        self.host = host


# This is an additional example: building disk images directly from python
# Could of course also have a version that generates the packer config from
# python
class PackerDiskImage(DynamicDiskImage):
    def __init__(self, system: sys_base.System, packer_config_path: StrPath) -> None:
        super().__init__(system)
        self.config_path = os.fspath(packer_config_path)
        self.vars: dict[str, str] = {}
        self._prepared: bool = False

    def available_formats(self) -> list[str]:
        return ["raw", "qcow2"]

    async def _prepare_format(self, inst: inst_base.Instantiation, format: str) -> None:
        if self._prepared:
            return
        self._prepared = True

        # --var and its value have to be separate arguments
        command = ["packer", "build"]
        for key, val in self.vars.items():
            command.extend(["--var", f"{key}={val}"])
        command.append(self.config_path)

        process = await asyncio.create_subprocess_exec(
            *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )

        stdout, stderr = await process.communicate()
        if stdout.strip():
            await inst.command_executor.msg_info(stdout.decode("utf-8", errors="replace"))

        if process.returncode == 0:
            await inst.command_executor.msg_info("packer image built successfully")
        else:
            await inst.command_executor.msg_error(stderr.decode("utf-8", errors="replace"))
            raise RuntimeError("failed to build image with packer")

    def toJSON(self) -> dict:
        json_obj = super().toJSON()
        json_obj["config_path"] = self.config_path
        json_obj["vars"] = utils_base.dict_to_json(self.vars)
        return json_obj

    @classmethod
    def fromJSON(cls, system: sys_base.System, json_obj: dict) -> tpe.Self:
        instance = super().fromJSON(system, json_obj)
        instance._prepared = False
        instance.config_path = utils_base.get_json_attr_top(json_obj, "config_path")
        vars_json = utils_base.get_json_attr_top(json_obj, "vars")
        instance.vars = utils_base.json_to_dict(vars_json)
        return instance


class ConfigFile(utils_base.IdObj, utils_base.InputArtifactSource):
    def __init__(self, file_name: str):
        super().__init__()
        # Name of the file in the image
        self.file_name: str = file_name

    def input_artifact_files(self) -> list[str]:
        return []

    @abc.abstractmethod
    def IOHandle(self, inst: inst_base.Instantiation) -> tp.IO:
        pass

    def toJSON(self) -> dict:
        json_obj = super().toJSON()
        json_obj["file_name"] = self.file_name
        return json_obj

    @classmethod
    def fromJSON(cls, json_obj) -> tpe.Self:
        instance = super().fromJSON(json_obj)
        instance.file_name = utils_base.get_json_attr_top(json_obj, "file_name")
        return instance


class ConfigFileLocal(ConfigFile):
    def __init__(self, file_name: str, path: StrPath):
        super().__init__(file_name)
        # Path of the local file to be added to the image
        self.path: str = os.fspath(path)
        self.open_mode: str = "rb"

    def IOHandle(self, inst: inst_base.Instantiation) -> tp.IO:
        path = inst.env.work_dir_or_abs(self.path, True)
        return open(path, self.open_mode)

    def toJSON(self) -> dict:
        json_obj = super().toJSON()
        json_obj["path"] = self.path
        json_obj["open_mode"] = self.open_mode
        return json_obj

    @classmethod
    def fromJSON(cls, json_obj) -> tpe.Self:
        instance = super().fromJSON(json_obj)
        instance.path = utils_base.get_json_attr_top(json_obj, "path")
        instance.open_mode = utils_base.get_json_attr_top(json_obj, "open_mode")
        return instance


class ConfigFileStr(ConfigFile):
    def __init__(self, file_name: str, string: str):
        super().__init__(file_name)
        self.string = string

    def IOHandle(self, inst: inst_base.Instantiation) -> tp.IO:
        return io.BytesIO(bytes(self.string, encoding="UTF-8"))

    def toJSON(self) -> dict:
        json_obj = super().toJSON()
        json_obj["string"] = self.string
        return json_obj

    @classmethod
    def fromJSON(cls, json_obj) -> tpe.Self:
        instance = super().fromJSON(json_obj)
        instance.string = utils_base.get_json_attr_top(json_obj, "string")
        return instance


class ConfigFileArtifact(ConfigFile):
    """Local filei, shipped to the runner if necessary as input artifact."""

    def __init__(self, file_name: str, path: StrPath):
        super().__init__(file_name)
        # Path of the local file, relative to where the script defining the system runs
        self.path: str = pathlib.Path(path).resolve().as_posix()
        # Name the file has inside the artifact, which is currently packed flat
        self.artifact_file_name: str = pathlib.PurePath(self.path).name
        self.open_mode: str = "rb"

    def input_artifact_files(self) -> list[str]:
        return [self.path]

    def IOHandle(self, inst: inst_base.Instantiation) -> tp.IO:
        artifact_path = pathlib.Path(inst.env.input_artifacts_dir(), self.artifact_file_name)
        if artifact_path.exists():
            return open(artifact_path, self.open_mode)
        # Local runs build no input artifact, the file is still where it was picked up
        local_path = pathlib.Path(self.path)
        if not local_path.exists():
            raise RuntimeError(
                f"config file '{self.file_name}' was neither shipped as an input artifact nor"
                f" available locally at '{self.path}'"
            )
        return open(local_path, self.open_mode)

    def toJSON(self) -> dict:
        json_obj = super().toJSON()
        json_obj["path"] = self.path
        json_obj["artifact_file_name"] = self.artifact_file_name
        json_obj["open_mode"] = self.open_mode
        return json_obj

    @classmethod
    def fromJSON(cls, json_obj) -> tpe.Self:
        instance = super().fromJSON(json_obj)
        instance.path = utils_base.get_json_attr_top(json_obj, "path")
        instance.artifact_file_name = utils_base.get_json_attr_top(json_obj, "artifact_file_name")
        instance.open_mode = utils_base.get_json_attr_top(json_obj, "open_mode")
        return instance
