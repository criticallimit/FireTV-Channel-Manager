import voluptuous as vol
from homeassistant import config_entries
from homeassistant.helpers import entity_registry
from homeassistant.exceptions import HomeAssistantError
from .transport import DirectADB, validated_host


class ConfigFlow(config_entries.ConfigFlow, domain="firetv_channel_manager"):
    VERSION = 1

    async def _setup_ip(self, user_input, entry=None):
        errors = {}
        if user_input is not None:
            try:
                host = validated_host(user_input["host"])
            except ValueError:
                errors["host"] = "invalid_ip"
            else:
                if any(e.entry_id != (entry.entry_id if entry else None) and
                       e.data.get("host") == host for e in self._async_current_entries()):
                    return self.async_abort(reason="already_configured")
                transport = DirectADB(self.hass, host)
                try:
                    info = await transport.discover()
                except HomeAssistantError:
                    errors["base"] = "cannot_connect"
                finally:
                    await transport.close()
                if not errors:
                    if entry is not None:
                        return self.async_update_reload_and_abort(entry, data=info)
                    await self.async_set_unique_id("ip:" + host)
                    self._abort_if_unique_id_configured()
                    return self.async_create_entry(title="Fire TV Channel Manager", data=info)
        default = (user_input or {}).get("host", "")
        if entry is not None and not default:
            default = entry.data.get("host", "")
            if not default and entry.data.get("entity_id"):
                registered = entity_registry.async_get(self.hass).async_get(entry.data["entity_id"])
                if registered and registered.config_entry_id:
                    old = self.hass.config_entries.async_get_entry(registered.config_entry_id)
                    if old:
                        default = old.data.get("host", "")
        return self.async_show_form(
            step_id="reconfigure" if entry else "user",
            data_schema=vol.Schema({vol.Required("host", default=default): str}),
            errors=errors)

    async def async_step_user(self, user_input=None):
        return await self._setup_ip(user_input)

    async def async_step_reconfigure(self, user_input=None):
        return await self._setup_ip(user_input, self._get_reconfigure_entry())
