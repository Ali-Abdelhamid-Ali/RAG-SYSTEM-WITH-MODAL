"""Deploy the separate BGE-M3 dense+sparse service with zero warm replicas."""

from pathlib import Path
import subprocess

import modal

from ..shared.modal_config import HttpServiceConfig
from ..shared.model_files import validate_model_artifacts
from .model_provenance import validate_pinned_model_provenance
from ..shared.server_process import stop_server_process, wait_for_server

PORT = 8000
MODEL_PATH = "/models/source/bge-m3-hybrid-5617a9f61b028005"
PREFIX = "HYBRID_BGE_SERVER"
app = modal.App("bge-m3-hybrid-inference")
image = modal.Image.from_dockerfile(Path(__file__).with_name("Dockerfile")).add_local_file(
    Path(__file__).with_name("http_server.py"), remote_path="/app/http_server.py", copy=True
).add_local_file(
    Path(__file__).with_name("model_provenance.py"), remote_path="/app/model_provenance.py", copy=True
)
volume = modal.Volume.from_name("rag-models")
config = HttpServiceConfig.from_env(PREFIX)


@app.server(image=image, volumes={"/models": volume}, port=PORT, env={**config.environment(PREFIX), "MODEL_PATH": MODEL_PATH}, **config.server_options())
class BGEHybridServer:
    @modal.enter()
    def start(self) -> None:
        validate_model_artifacts(Path(MODEL_PATH))
        validate_pinned_model_provenance(Path(MODEL_PATH))
        self.process = subprocess.Popen(["python", "/app/http_server.py"], start_new_session=True)
        try:
            wait_for_server(self.process, PORT, config.startup_timeout, engine="BGE-M3 hybrid service")
        except BaseException:
            stop_server_process(self.process)
            raise

    @modal.exit()
    def stop(self) -> None:
        stop_server_process(getattr(self, "process", None))
