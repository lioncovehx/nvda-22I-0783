"""One-time browser activation for a hosted, single-process listener."""
from hmac import compare_digest
import os
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit

from fastapi import HTTPException
from pydantic import BaseModel, Field

from .agent import Agent, load, save


class Activation(BaseModel):
    api_url: str = Field(max_length=512)
    token: str = Field(min_length=1, max_length=2048)
    session_id: str = Field(min_length=1, max_length=128)
    setup_code: str = Field(min_length=1, max_length=128)


class HostedSetup:
    def __init__(self, env):
        self.env = dict(env)
        self.code = env.get("HOSTED_SETUP_CODE", "")
        self.url = env.get("HOSTED_MARKET_API_URL", "").strip().rstrip("/")
        self.path = Path(env.get("EVIDENCE_PATH", "runtime")) / "hosted-replay.json"
        self.lock = Lock()
        if (self.code or self.url) and len(self.code) < 24:
            raise ValueError("Hosted setup needs a strong code")
        if self.url:
            parts = urlsplit(self.url)
            if (parts.scheme != "https" or not parts.hostname or parts.username
                    or parts.password or parts.query or parts.fragment):
                raise ValueError("Hosted setup needs an instructor HTTPS base URL")

    @classmethod
    def from_env(cls):
        return cls(os.environ)

    @property
    def enabled(self):
        return bool(self.code) and self.env.get("DATA_MODE", "offline") == "offline"

    def _replay(self, config):
        return Agent(self.env | config | {"DATA_MODE": "replay", "MARKET_API_URL": self.url})

    def restore(self):
        if self.enabled and self.path.is_file():
            config = load(self.path)
            if config.pop("MARKET_API_URL") != self.url:
                raise ValueError("Stored replay URL differs from the approved host configuration")
            return self._replay(config)
        return None

    def activate(self, app, body):
        if not self.enabled:
            raise HTTPException(404)
        if not compare_digest(body.setup_code.encode(), self.code.encode()):
            raise HTTPException(403, "Invalid setup code")
        if not self.url:
            raise HTTPException(503, "Waiting for the approved instructor API URL")
        if body.api_url.strip().rstrip("/") != self.url:
            raise HTTPException(400, "Use the instructor's approved API base URL")
        if not body.token.isascii() or any(not 33 <= ord(char) <= 126 for char in body.token):
            raise HTTPException(400, "Invalid token format")
        session = body.session_id.strip()
        if not session or any(ord(char) < 32 for char in session):
            raise HTTPException(400, "Invalid session ID")

        with self.lock:
            if self.path.exists():
                raise HTTPException(409, "Replay has already been configured")
            config = {"MARKET_API_TOKEN": body.token, "SESSION_ID": session}
            replacement = self._replay(config)
            # The existing atomic writer creates a private temporary file.
            save(self.path, config | {"MARKET_API_URL": self.url})
            app.state.agent.stop()
            app.state.agent = replacement
            replacement.start()
        return {"configured": True}


PAGE = """<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>NVDA replay setup</title>
<style>
body{font:16px system-ui,sans-serif;background:#f6f7fa;color:#202938;margin:0}
main{max-width:32rem;margin:8vh auto;padding:2rem;background:white;border:1px solid #dee3eb;border-radius:12px}
label,input,button{display:block}label{margin:1rem 0}input{box-sizing:border-box;width:100%;padding:.65rem;margin-top:.35rem;font:inherit}
button{padding:.7rem 1rem;background:#1947a1;border:0;border-radius:6px;color:white;font:inherit}button:disabled{opacity:.6}
</style>
<main><h1>NVDA replay setup</h1>
<form autocomplete="off" hidden>
<label>Instructor API base URL<input name="api_url" type="url" maxlength="512" required></label>
<label>Session ID<input name="session_id" maxlength="128" required></label>
<label>API token<input name="token" type="password" maxlength="2048" required></label>
<label>One-time setup code<input name="setup_code" type="password" maxlength="128" required></label>
<button>Start replay</button>
</form>
<p role="status" id="status"></p></main>
<script>
const form = document.querySelector("form");
const status = document.querySelector("#status");
const button = form.querySelector("button");
async function refresh() {
  const response = await fetch("/setup/status");
  if (!response.ok) return;
  const data = await response.json();
  form.hidden = data.configured || !data.can_activate;
  if (data.configured) {
    status.textContent = "Replay configured. Listener state: " + data.state;
  } else if (!data.can_activate) {
    status.textContent = "Waiting for the approved instructor API URL.";
  }
}
form.addEventListener("submit", async (event) => {
  event.preventDefault();
  button.disabled = true;
  try {
    const response = await fetch("/setup", {method:"POST", headers:{"Content-Type":"application/json"},
      body:JSON.stringify(Object.fromEntries(new FormData(form)))});
    if (!response.ok) {
      const result = await response.json();
      status.textContent = typeof result.detail === "string" ? result.detail : "Check the form fields.";
      return;
    }
    form.reset();
    await refresh();
  } catch {
    status.textContent = "The server could not be reached. Check replay status and try again.";
  } finally {
    button.disabled = false;
  }
});
refresh();
setInterval(refresh, 5000);
</script></html>
"""
