"""Importable in-image Modal lifecycle; configuration-only imports stay offline."""
import modal

from scr.gpu_modal.query_path_inference.deployment import Server as GenerationServer


class Server(GenerationServer):
    # These descriptors must exist on a fresh container import, not only after
    # build_app() ran in the deployer's process. Modal loads this module by name.
    @modal.enter()
    def start(self) -> None:
        super().start()

    @modal.exit()
    def stop(self) -> None:
        super().stop()


class SnapshotServer(Server):
    # SDK 1.6.2 refuses a snap=True descriptor when snapshots are disabled.
    # Keep separate importable classes so the ordinary path remains valid.
    @modal.enter(snap=True)
    def prepare_snapshot(self) -> None:
        GenerationServer.prepare_snapshot(self)
