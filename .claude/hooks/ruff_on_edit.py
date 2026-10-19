"""
Hook PostToolUse: pasa ruff por el fichero que se acaba de editar.

Por que existe
--------------
Las reglas escritas en lenguaje natural se cumplen de forma probabilistica. Esta es la version
determinista: tras cada Edit o Write sobre un .py, ruff corrige lo que puede y lo que no queda
se reinyecta en el contexto del agente para que lo arregle en el momento, sin esperar al
pre-commit ni al CI.

Contrato con Claude Code
------------------------
- Entrada: JSON por stdin, con `tool_input.file_path` (o `tool_response.filePath`).
- Salida: JSON por stdout. `hookSpecificOutput.additionalContext` es el texto que llega al
  agente; `systemMessage` es lo que ve la persona.
- Codigo de salida 0 siempre: este hook informa, no bloquea. Un fallo suyo no debe impedir una
  edicion legitima. El gate que bloquea es el pre-commit.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _emit(context: str | None = None, message: str | None = None) -> None:
    out: dict[str, object] = {}
    if context:
        out["hookSpecificOutput"] = {
            "hookEventName": "PostToolUse",
            "additionalContext": context,
        }
    if message:
        out["systemMessage"] = message
    if out:
        json.dump(out, sys.stdout)
    raise SystemExit(0)


def main() -> None:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        _emit()

    tool_input = payload.get("tool_input") or {}
    tool_response = payload.get("tool_response") or {}
    raw = tool_input.get("file_path") or tool_response.get("filePath") or ""
    if not raw:
        _emit()

    path = Path(str(raw))
    if path.suffix != ".py" or not path.is_file():
        _emit()

    # Solo ficheros del proyecto: no tocar nada del scratchpad ni de fuera del repositorio.
    try:
        path.resolve().relative_to(PROJECT_ROOT)
    except ValueError:
        _emit()

    try:
        proc = subprocess.run(
            [sys.executable, "-m", "ruff", "check", "--fix", "--output-format", "concise", str(path)],
            capture_output=True,
            text=True,
            cwd=PROJECT_ROOT,
            timeout=60,
        )
    except Exception as exc:
        _emit(message=f"ruff no se pudo ejecutar en {path.name}: {type(exc).__name__}")

    salida = (proc.stdout or "").strip()
    if proc.returncode == 0:
        _emit()

    rel = path.resolve().relative_to(PROJECT_ROOT).as_posix()
    _emit(
        context=(
            f"ruff deja hallazgos sin resolver en {rel} tras aplicar los arreglos automaticos. "
            f"Corrigelos antes de continuar:\n\n{salida}"
        ),
        message=f"ruff: hallazgos pendientes en {rel}",
    )


if __name__ == "__main__":
    main()
