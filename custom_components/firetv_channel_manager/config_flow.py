import voluptuous as vol
from homeassistant import config_entries
from homeassistant.helpers import selector, entity_registry
class ConfigFlow(config_entries.ConfigFlow, domain="firetv_channel_manager"):
    VERSION = 1
    async def async_step_user(self, user_input=None):
        errors = {}
        if user_input is not None:
            entity = user_input["entity_id"]
            reg = entity_registry.async_get(self.hass).async_get(entity)
            if reg is None or reg.platform != "androidtv":
                errors["base"] = "invalid_adb"
            else:
                await self.async_set_unique_id(reg.id)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(title="Fire TV Channel Manager", data=user_input)
        return self.async_show_form(step_id="user", data_schema=vol.Schema({vol.Required("entity_id"): selector.EntitySelector(selector.EntitySelectorConfig(domain="media_player", integration="androidtv"))}), errors=errors)
