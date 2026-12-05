"""Browser setup for a hosted, single-process replay listener."""
from datetime import datetime
import os
from pathlib import Path
from threading import Lock
import time

from fastapi import HTTPException
from pydantic import BaseModel, Field

from .agent import Agent, discover_session, load, save
from .hosted_http import HostedHTTP, public_https_origin


class Activation(BaseModel):
    api_url: str = Field(max_length=512)
    token: str = Field(min_length=1, max_length=2048)


class HostedSetup:
    def __init__(self, env):
        self.env = dict(env)
        self.allow_browser = env.get("HOSTED_SETUP_ENABLED", "").lower() == "true"
        self.path = Path(env.get("EVIDENCE_PATH", "runtime")) / "hosted-replay.json"
        self.lock = Lock()

    @classmethod
    def from_env(cls):
        return cls(os.environ)

    @property
    def enabled(self):
        return self.allow_browser and self.env.get("DATA_MODE", "offline") == "offline"

    def _replay(self, config):
        return Agent(self.env | config | {"DATA_MODE": "replay"}, http=HostedHTTP())

    def restore(self):
        if self.enabled and self.path.is_file():
            config = load(self.path)
            public_https_origin(config["MARKET_API_URL"])
            return self._replay(config)
        return None

    @staticmethod
    def can_activate(agent):
        if agent.mode == "offline":
            return True
        cutoff = agent.saved.get("cutoff")
        return (agent.saved.get("phase") == "FINISHED" and cutoff is not None
                and datetime.fromisoformat(cutoff).timestamp() <= time.time())

    def activate(self, app, body):
        if not self.enabled:
            raise HTTPException(404)
        if not body.token.isascii() or any(not 33 <= ord(char) <= 126 for char in body.token):
            raise HTTPException(400, "Invalid token format")

        with self.lock:
            current = app.state.agent
            if not self.can_activate(current):
                raise HTTPException(409, "The current replay is active or finishing evidence")
            url = body.api_url.strip().rstrip("/")
            try:
                public_https_origin(url)
                session, phase = discover_session(url, body.token, HostedHTTP())
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from None
            if phase == "FINISHED" or (current.mode == "replay" and current.session == session):
                raise HTTPException(409, "The API is still serving the previous replay session")
            config = {"MARKET_API_URL": url, "MARKET_API_TOKEN": body.token, "SESSION_ID": session}
            replacement = self._replay(config)
            # The existing atomic writer creates a private temporary file.
            save(self.path, config)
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
<label>API token<input name="token" type="password" maxlength="2048" required></label>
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
  form.hidden = !data.can_activate;
  if (data.configured) {
    status.textContent = "Replay configured. Listener state: " + data.state;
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
