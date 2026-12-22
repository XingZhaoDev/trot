"""Make one real API call with your trot config and save it for the offline tests.

    python scripts/record_sample.py            uses ~/.trot/config.json
    python scripts/record_sample.py MODEL      with another model

This costs a fraction of a cent. The key is sent in a header, which is not saved.
"""

import json
import os
import sys
from pathlib import Path

import httpx

from trot.providers.select import make_provider
from trot.session import Config, load_user_config, user_message
from trot.tools.bash import SCHEMA

SAMPLES = Path(__file__).parent.parent / "tests" / "samples"


class Recorder(httpx.HTTPTransport):
    def handle_request(self, request):
        response = super().handle_request(request)
        body = b"".join(response.stream)
        response.close()
        self.saved = (request.read(), body)
        headers = [(k, v) for k, v in response.headers.items() if k != "content-length"]
        return httpx.Response(response.status_code, headers=headers, stream=httpx.ByteStream(body))


config = Config.from_dict(load_user_config())
model = sys.argv[1] if len(sys.argv) > 1 else config.model
key = os.environ.get(config.api_key_env) if config.api_key_env else None
if not model or (config.api_key_env and not key):
    sys.exit(f"set a model, and the environment variable {config.api_key_env}")

recorder = Recorder()
config.model = model
provider = make_provider(config, recorder)
question = [user_message("Use the tool to list the files here. Say in a few words that you will.")]
reply = provider.complete("You can run commands.", question, [SCHEMA], lambda text: None)
sent, received = recorder.saved
if key and (key.encode() in sent or key.encode() in received):
    sys.exit("the key is in the recorded data; nothing was saved")
SAMPLES.joinpath("live_request.json").write_text(
    json.dumps(json.loads(sent), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
)
SAMPLES.joinpath("live_response.sse").write_bytes(received)
print(json.dumps(reply.message, ensure_ascii=False, indent=2))
print(reply.usage)
print(f"saved to {SAMPLES}")
