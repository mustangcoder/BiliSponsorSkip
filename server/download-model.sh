#!/usr/bin/env bash
set -euo pipefail
dir="${MODEL_DIR:-model}"
mkdir -p "$dir"
base=https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main
fetch() {
    local name="$1" digest="$2" tmp
    tmp=$(mktemp "$dir/$name.XXXXXX")
    curl --proto '=https' --proto-redir '=https' --fail --location --retry 2 --output "$tmp" "$base/$name"
    python3 - "$tmp" "$digest" <<'PY'
import hashlib, pathlib, sys
path=pathlib.Path(sys.argv[1])
with path.open("rb") as f:
    if hashlib.file_digest(f,"sha256").hexdigest()!=sys.argv[2]:
        raise SystemExit("下载内容的 SHA-256 不匹配")
PY
    mv "$tmp" "$dir/$name"
}
fetch tokens.txt f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc
fetch model.int8.onnx c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51
