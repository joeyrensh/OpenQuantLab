"""Load and render reusable custom-prompt presets for the AI analysis panel."""

from dash import html
from ruamel.yaml import YAML

from finance import FINANCE_ROOT


PROMPT_PRESETS_PATH = FINANCE_ROOT / "conf" / "prompts" / "custom_query_presets.yaml"


def load_common_prompt_presets():
    config = YAML(typ="safe").load(PROMPT_PRESETS_PATH.read_text(encoding="utf-8"))
    presets = config.get("presets", []) if isinstance(config, dict) else []
    return [
        preset
        for preset in presets
        if isinstance(preset, dict)
        and preset.get("value")
        and preset.get("label")
        and preset.get("prompt")
    ]


def common_prompt_buttons(scope):
    """Render clickable capsule buttons for the shared prompt preset list."""
    return [
        html.Button(
            preset["label"],
            id={"type": "ai-summary-prompt-preset", "index": preset["value"], "scope": scope},
            n_clicks=0,
            type="button",
            className="ai-summary-prompt-chip",
            title="Fill the prompt input with this template",
        )
        for preset in load_common_prompt_presets()
    ]


def common_prompt_for_value(value):
    """Resolve a selected preset's full template (sent to the model), not its summary."""
    for preset in load_common_prompt_presets():
        if preset["value"] == value:
            return preset["prompt"]
    return None


def common_prompt_summary_for_value(value):
    """Short text shown in the prompt box when a preset is chosen (never the full template).

    Falls back to the preset label so the panel always shows a brief, human-readable line
    instead of dumping the entire prompt into the visible editor.
    """
    for preset in load_common_prompt_presets():
        if preset["value"] == value:
            return (preset.get("summary") or preset["label"]).strip()
    return None


def is_preset_summary(text):
    """True when the editor still holds a preset's unmodified summary (not user-typed text)."""
    if not text:
        return False
    stripped = text.strip()
    for preset in load_common_prompt_presets():
        summary = (preset.get("summary") or preset["label"]).strip()
        if stripped == summary:
            return True
    return False


def preset_template_for_summary(text):
    """Return the full template whose summary matches ``text``, or None if it was edited."""
    if not text:
        return None
    stripped = text.strip()
    for preset in load_common_prompt_presets():
        summary = (preset.get("summary") or preset["label"]).strip()
        if stripped == summary:
            return preset["prompt"]
    return None
