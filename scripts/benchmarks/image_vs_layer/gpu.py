"""Golden image, layer and direct installation on one GPU VM at a time, up to the first verified CUDA computation.

layer            SquashFS layer on a volume; the VM mounts its own read-only clone of a snapshot
snapshot-golden  complete OS image, published as a volume snapshot; the VM boots a clone
direct           the VM boots the plain image and installs the same packages itself

All three use the same OS image with the NVIDIA driver. A probe VM checks the driver before the first measurement.
Builds run on the builder flavor without a GPU. A computation on the CPU is a failure.
"""

import uuid

from .campaign import brief
from .cloud import Stop
from .cold import Cold

ARMS = ("layer", "snapshot-golden", "direct")
# The pinned CUDA build; `valid` demands the same version and runtime from every VM.
WHEEL = (
    "https://download-r2.pytorch.org/whl/cu126/torch-2.8.0%2Bcu126-cp312-cp312-manylinux_2_28_x86_64.whl"
    "#sha256=ce6e6a1f4803ad62d1fe51cec3fe5ca14bcd8bc7cace7b09d5590f8147fa16ad"
)


def valid(proof, arm):
    return (
        proof["success"]
        and proof["framework_version"] == "2.8.0+cu126"
        and proof["tensor_device"] == "cuda:0"
        and proof.get("cuda_available") is True
        and proof.get("device_count") == 1
        and proof.get("cuda_runtime") == "12.6"
        and proof.get("cuda_allocated_bytes", 0) > 0
        and proof["iterations"] == 10
        and proof["checked_elements"] == 1024**2
        and proof["checksum"] == 2 * 1024**3
        and proof["max_abs_error"] == 0
    )


class Gpu(Cold):
    PACKAGES = {**Cold.PACKAGES, "direct": ["python3-venv"]}
    WHEEL, BOOT = WHEEL, 40  # a direct installation needs room for the OS, the downloads and the unpacked packages
    valid = staticmethod(valid)

    def __init__(self, *a, **k):
        super().__init__(*a, consumers=1, **k)
        self.versions = None

    def install_options(self):
        """Every installation after the first one gets the versions that the first one resolved."""
        return {"pins": self.versions or []}

    def installed(self, row):
        found = row["packages"]
        if self.versions is None:
            self.versions = found
            self.rec("package_versions", packages=found)
        elif found != self.versions:
            raise RuntimeError(f"package versions differ: {sorted(set(found) ^ set(self.versions))}"[:380])

    def facts(self, row):
        proof = row["proof"]
        return {"gpu": proof.get("device_name"), "nvidia_smi": proof.get("nvidia_smi")}

    def probe(self):
        """Is the driver in the OS image? Asked once with a VM that is not measured."""
        self.admit(builders=0, consumers=1, volumes=1, gib=self.BOOT, snapshots=0)
        boot = self.create("volume", "probe-boot", self.BOOT, image=self.base_image)
        cfg = {"arm": "probe-gpu", "nonce": uuid.uuid4().hex}
        try:
            sid, _, _ = self.create("server", "probe", self.user_data(cfg), [boot], begin=self.monotonic())
            self.rec("gpu_probe", driver=self.result(sid, cfg, 1000)["driver"])
        except Exception as error:
            self.save_consoles("probe")
            raise Stop(f"no working GPU driver in the OS image: {brief(error, 300)}") from error
        self.clear("probe")
        self.cloud.delete_volume(boot)

    def run(self, specs):
        self.probe()
        return super().run(specs)
