from autopilot_studio.plugin_sdk import PLUGIN_API_VERSION as PLUGIN_API_VERSION


def invoke(operation: str, payload: dict[str, object]) -> dict[str, object]:
    if operation != "describe":
        raise ValueError("Unknown operation")
    return {"runtime": "python", "fields": len(payload)}
