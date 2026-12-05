FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 GIT_PYTHON_REFRESH=quiet
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY src src
COPY tests tests
COPY evidence/seed evidence/seed
COPY data/nvda.csv.dvc data/nvda.csv.dvc
COPY evidence/dvc-store evidence/dvc-store
RUN python - <<'PY'
import hashlib
from pathlib import Path
from shutil import copyfile
import yaml

digest = yaml.safe_load(Path("data/nvda.csv.dvc").read_text())["outs"][0]["md5"]
source = Path("evidence/dvc-store/files/md5") / digest[:2] / digest[2:]
assert hashlib.md5(source.read_bytes()).hexdigest() == digest, "Packaged DVC data mismatch"
Path("/data").mkdir()
copyfile(source, "/data/nvda.csv")
PY
ENV DATASET_PATH=/data/nvda.csv EVIDENCE_PATH=/evidence
EXPOSE 8000
CMD ["uvicorn", "src.api:app", "--host", "0.0.0.0", "--port", "8000"]
