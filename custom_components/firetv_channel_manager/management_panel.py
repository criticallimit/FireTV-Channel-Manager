"""Native admin-only Home Assistant management panel."""
from pathlib import Path
from homeassistant.components import frontend, panel_custom
from homeassistant.components.http import StaticPathConfig

PANEL_PATH = "firetv-manager"
STATIC_PATH = "/firetv-manager-assets/panel.js"
_STATE = "firetv_manager_panel_registration"


async def async_register_management_panel(hass):
    state = hass.data.setdefault(_STATE, {"static": False, "registered": False})
    if state["registered"]:
        return
    if not state["static"]:
        await hass.http.async_register_static_paths([
            StaticPathConfig(STATIC_PATH, str(Path(__file__).parent / "frontend" / "panel.js"), False)
        ])
        state["static"] = True
    await panel_custom.async_register_panel(
        hass, webcomponent_name="firetv-manager-panel",
        frontend_url_path=PANEL_PATH, module_url=STATIC_PATH,
        sidebar_title="Fire TV Manager", sidebar_icon="mdi:television",
        require_admin=True,
    )
    state["registered"] = True


def async_remove_management_panel(hass):
    state = hass.data.get(_STATE)
    if state and state["registered"]:
        frontend.async_remove_panel(hass, PANEL_PATH)
        state["registered"] = False
