import voluptuous as vol
from homeassistant import config_entries
from homeassistant.helpers import entity_registry
from homeassistant.exceptions import HomeAssistantError
from .transport import DirectADB, validated_host, normalize_mac
from .turnstile import OPTION, PairingError, start_pairing, finish_pairing


class ConfigFlow(config_entries.ConfigFlow, domain="firetv_channel_manager"):
    VERSION = 1

    @staticmethod
    def async_get_options_flow(config_entry):
        return TurnstileOptionsFlow()

    def _entry_host(self, entry):
        host = entry.data.get("host")
        if not host and entry.data.get("entity_id"):
            registered = entity_registry.async_get(self.hass).async_get(entry.data["entity_id"])
            if registered and registered.config_entry_id:
                old = self.hass.config_entries.async_get_entry(registered.config_entry_id)
                if old:
                    host = old.data.get("host")
        return host or ""

    async def _setup_ip(self, user_input, entry=None):
        errors = {}
        if user_input is not None:
            manual = user_input.get("wake_mac", "").strip()
            wake_mac = normalize_mac(manual) if manual else None
            if manual and wake_mac is None:
                errors["wake_mac"] = "invalid_mac"
            try:
                host = validated_host(user_input["host"])
            except ValueError:
                errors["host"] = "invalid_ip"
            else:
                if errors:
                    return self._show_ip_form(user_input, entry, errors)
                others = [e for e in self._async_current_entries()
                          if entry is None or e.entry_id != entry.entry_id]
                if any(self._entry_host(e) == host for e in others):
                    return self.async_abort(reason="already_configured")
                transport = DirectADB(self.hass, host)
                try:
                    info = await transport.discover()
                except HomeAssistantError:
                    errors["base"] = "cannot_connect"
                finally:
                    await transport.close()
                if not errors:
                    info = dict(info)
                    # Manual wake destination is separate from discovered device identity.
                    if wake_mac:
                        info["wake_mac"] = wake_mac
                    mac = info.get("mac")
                    if mac and any(e.data.get("mac") == mac for e in others):
                        return self.async_abort(reason="already_configured")
                    if entry is not None:
                        old_mac = entry.data.get("mac")
                        old_host = self._entry_host(entry)
                        if old_mac and mac and mac != old_mac:
                            errors["base"] = "different_device"
                        elif old_host and host != old_host and not (old_mac and mac == old_mac):
                            errors["base"] = "different_device"
                        else:
                            if old_mac and not mac:
                                info["mac"] = old_mac
                            self._pending_info = {**entry.data, **info}
                            self._pending_entry = entry
                            return await self.async_step_pairing()
                    else:
                        await self.async_set_unique_id("mac:" + mac if mac else "ip:" + host)
                        self._abort_if_unique_id_configured()
                        self._pending_info = info
                        self._pending_entry = None
                        return await self.async_step_pairing()
        return self._show_ip_form(user_input, entry, errors)

    def _show_ip_form(self, user_input, entry, errors):
        default = (user_input or {}).get("host", "")
        if entry is not None and not default:
            default = self._entry_host(entry)
        default_mac = ((user_input or {}).get("wake_mac", "") if user_input is not None
                       else (entry.data.get("wake_mac") or entry.data.get("mac") or "") if entry else "")
        return self.async_show_form(
            step_id="reconfigure" if entry else "user",
            data_schema=vol.Schema({vol.Required("host", default=default): str,
                                    vol.Optional("wake_mac", default=default_mac): str}),
            errors=errors)

    async def async_step_user(self, user_input=None):
        return await self._setup_ip(user_input)

    def _finish_setup(self, pairing=None):
        """Commit connection settings only after successful pairing or explicit skip."""
        entry = self._pending_entry
        if entry is None:
            return self.async_create_entry(
                title="Smart TV Manager for Amazon Fire TV",
                data=self._pending_info, options={OPTION: pairing} if pairing else {})
        options = dict(entry.options)
        if pairing is not None:
            options[OPTION] = pairing
        elif (options.get(OPTION) or {}).get("host") != self._pending_info["host"]:
            # An authorization is bound to the exact host; never reuse it at a new IP.
            options.pop(OPTION, None)
        return self.async_update_reload_and_abort(
            entry, data=self._pending_info, options=options)

    async def async_step_pairing(self, user_input=None):
        """Continue initial setup or reconfiguration with explicit PIN pairing."""
        errors = {}
        if user_input is not None:
            if not user_input["pair"]:
                return self._finish_setup()
            try:
                self._fingerprint = await start_pairing(self.hass, self._pending_info["host"])
            except PairingError as exc:
                errors["base"] = exc.code
            except HomeAssistantError:
                errors["base"] = "turnstile_connect"
            else:
                return await self.async_step_pairing_pin()
        existing = self._pending_entry
        saved = (existing.options.get(OPTION) or {}) if existing else {}
        already_paired = (saved.get("host") == self._pending_info["host"]
                          and bool(saved.get("token")) and bool(saved.get("fingerprint")))
        return self.async_show_form(step_id="pairing",
            data_schema=vol.Schema({vol.Required("pair", default=not already_paired): bool}), errors=errors)

    async def async_step_pairing_pin(self, user_input=None):
        errors = {}
        if user_input is not None:
            try:
                pairing = await finish_pairing(self.hass, self._pending_info["host"],
                                               self._fingerprint, user_input["pin"])
            except HomeAssistantError:
                errors["base"] = "turnstile_pin"
            else:
                return self._finish_setup(pairing)
        return self.async_show_form(step_id="pairing_pin",
            data_schema=vol.Schema({vol.Required("pin"): str}), errors=errors)

    async def async_step_reconfigure(self, user_input=None):
        return await self._setup_ip(user_input, self._get_reconfigure_entry())


class TurnstileOptionsFlow(config_entries.OptionsFlow):
    """Optional PIN pairing; no reload of ADB or existing entities."""

    async def async_step_init(self, user_input=None):
        errors = {}
        if user_input is not None:
            if user_input.get("pair", True):
                try:
                    self._fingerprint = await start_pairing(self.hass, self.config_entry.data.get("host"))
                    return await self.async_step_pin()
                except PairingError as exc:
                    errors["base"] = exc.code
                except HomeAssistantError:
                    errors["base"] = "turnstile_connect"
            else:
                options = dict(self.config_entry.options)
                options.pop(OPTION, None)
                return self.async_create_entry(title="", data=options)
        return self.async_show_form(step_id="init",
            data_schema=vol.Schema({vol.Required("pair", default=True): bool}), errors=errors)

    async def async_step_pin(self, user_input=None):
        errors = {}
        if user_input is not None:
            try:
                pairing = await finish_pairing(self.hass, self.config_entry.data.get("host"),
                                               self._fingerprint, user_input["pin"])
            except HomeAssistantError:
                errors["base"] = "turnstile_pin"
            else:
                return self.async_create_entry(title="", data={**self.config_entry.options, OPTION: pairing})
        return self.async_show_form(step_id="pin",
            data_schema=vol.Schema({vol.Required("pin"): str}), errors=errors)
