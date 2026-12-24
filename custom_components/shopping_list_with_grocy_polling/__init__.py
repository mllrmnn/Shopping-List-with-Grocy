import logging
import re
import uuid
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, asyncio
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_registry import async_get as async_get_entity_registry

from .analysis_const import CONF_ANALYSIS_SETTINGS
from .apis.shopping_list_with_grocy_polling import ShoppingListWithGrocyApi
from .const import (
    DEFAULT_IMAGE_DOWNLOAD_SIZE,
    CONF_IMAGE_REFRESH_INTERVAL_HOURS,
    CONF_IMAGE_REFRESH_MODE,
    CONF_IMAGE_REFRESH_TIME,
    CONF_POLL_INTERVAL_SECONDS,
    CONF_REFRESH_AFTER_ADD_PRODUCT,
    CONF_REFRESH_AFTER_REMOVE_PRODUCT,
    CONF_REQUEST_SPACING_MS,
    CONF_SELECTION_CRITERIA,
    DOMAIN,
)
from .coordinator import ShoppingListWithGrocyCoordinator
from .frontend import async_setup_frontend, async_unload_frontend
from .schema import configuration_schema
from .services import (
    async_remove_restart_repair_issue,
    async_setup_services,
    async_unload_services,
)
from .utils import update_domain_data

LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = configuration_schema
PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.SWITCH,
    Platform.TODO,
]

MIN_TIME_BETWEEN_UPDATES = timedelta(seconds=60)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Set up the Shopping List with Grocy component."""
    if DOMAIN not in hass.data:
        hass.data[DOMAIN] = {
            "_translation_key": "component.shopping_list_with_grocy_polling.ui.panel.title"
        }

    if "suggestions" not in hass.data[DOMAIN]:
        hass.data[DOMAIN]["suggestions"] = {"products": [], "last_update": None}

    try:
        await async_setup_frontend(hass)
    except Exception as e:
        LOGGER.error("Failed to set up frontend: %s", str(e))
        pass

    update_domain_data(hass, "configuration", CONFIG_SCHEMA(config).get(DOMAIN, {}))
    return True


# Dashboards can watch this state and stop reading the product sensors while the
# entry is reloading; otherwise every removed sensor re-renders their templates.
RELOADING_STATE = f"{DOMAIN}.reloading"


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry):
    LOGGER.info("ðŸ”„ Initializing Shopping List with Grocy")

    migration_success = True
    if entry.version < 10:
        LOGGER.debug("ðŸ”„ Running migration...")
        migration_success = await async_migrate_entry(hass, entry)
        if not migration_success:
            LOGGER.error("âŒ Migration failed. Initialization stopped.")
            return False
    else:
        LOGGER.debug("âœ”ï¸ Migration already up to date.")

    if not migration_success:
        LOGGER.error("âŒ Migration failed. Initialization stopped.")
        return False

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN].setdefault("instances", {})
    hass.data[DOMAIN].setdefault("entities", {})
    hass.data[DOMAIN].setdefault("ha_started_handled", False)
    hass.data[DOMAIN].setdefault("recent_multiple_choices", {})

    config = {**entry.data, **(entry.options or {})}
    verify_ssl = config.get("verify_ssl", True)

    api = ShoppingListWithGrocyApi(
        async_get_clientsession(hass, verify_ssl=verify_ssl), hass, config
    )
    session = async_get_clientsession(hass)
    coordinator = ShoppingListWithGrocyCoordinator(hass, session, entry, api)

    api.coordinator = coordinator

    hass.data[DOMAIN]["instances"]["coordinator"] = coordinator
    hass.data[DOMAIN]["instances"]["session"] = session
    hass.data[DOMAIN]["instances"]["api"] = api
    hass.data[DOMAIN]["todo_initialized"] = False
    hass.data[DOMAIN][entry.entry_id] = coordinator
    entry.async_on_unload(entry.add_update_listener(async_update_entry))

    if "shopping_lists" not in hass.data[DOMAIN]:
        hass.data[DOMAIN]["shopping_lists"] = []

    deleted = await remove_restored_entities(hass)

    if deleted:
        await asyncio.sleep(3)

    await coordinator.async_config_entry_first_refresh()
    await coordinator.async_setup_image_schedule()

    if DOMAIN in hass.data and hass.data[DOMAIN]["todo_initialized"]:
        LOGGER.info("âš ï¸ TODO setup already initialized, skipping duplicate setup.")
    else:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    async_setup_services(hass)

    try:
        await async_remove_restart_repair_issue(hass)
    except Exception:
        pass

    try:

        def _update_blueprints():
            import hashlib
            import shutil
            from pathlib import Path

            def file_sha256(path):
                return (
                    hashlib.sha256(path.read_bytes()).hexdigest()
                    if path.exists()
                    else ""
                )

            blueprint_names = [
                "grocy_smart_voice_assistant.yaml",
            ]

            dest_dir = Path(hass.config.path(f"blueprints/automation/{DOMAIN}"))
            dest_dir.mkdir(parents=True, exist_ok=True)

            updated = False

            for blueprint_name in blueprint_names:
                src = Path(__file__).parent / "blueprints" / blueprint_name
                dest = dest_dir / blueprint_name

                if not dest.exists() or file_sha256(src) != file_sha256(dest):
                    shutil.copy(src, dest)
                    LOGGER.info(
                        "ðŸ“„ Blueprint '%s' copied or updated to '%s'",
                        blueprint_name,
                        dest,
                    )
                    updated = True
                else:
                    LOGGER.debug(
                        "Blueprint '%s' already present and up to date", blueprint_name
                    )

            if dest_dir.exists():
                for existing_file in dest_dir.glob("*.yaml"):
                    if existing_file.name not in blueprint_names:
                        LOGGER.info(
                            "ðŸ—‘ï¸ Removing obsolete blueprint: '%s'", existing_file.name
                        )
                        existing_file.unlink()
                        updated = True

            return updated

        any_blueprint_updated = await hass.async_add_executor_job(_update_blueprints)

        if any_blueprint_updated:
            try:
                LOGGER.info("Reloading automations to use updated blueprints...")
                await hass.services.async_call("automation", "reload")
                LOGGER.info("Automations reloaded successfully")
            except Exception as reload_e:
                LOGGER.warning(
                    "Could not reload automations automatically: %s", str(reload_e)
                )

    except Exception as e:
        LOGGER.warning("Unable to automatically copy or update blueprints: %s", str(e))

    hass.states.async_set(RELOADING_STATE, "off")
    return True


async def remove_old_entities_and_init(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: ShoppingListWithGrocyCoordinator,
):
    deleted = await remove_restored_entities(hass)

    if deleted:
        await asyncio.sleep(3)

    if entry.state == ConfigEntryState.SETUP_IN_PROGRESS:
        await coordinator.async_config_entry_first_refresh()
        LOGGER.info("Coordinator first refresh done")
    else:
        await coordinator.async_refresh()
    await coordinator.async_setup_image_schedule()

    if DOMAIN in hass.data and "todo_setup_done" in hass.data[DOMAIN]:
        LOGGER.info("TODO setup already initialized, skipping duplicate setup.")
    else:
        hass.data[DOMAIN]["todo_setup_done"] = True
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    async_setup_services(hass)

    try:
        await async_remove_restart_repair_issue(hass)
    except Exception:
        pass


async def remove_restored_entities(hass: HomeAssistant):
    entity_registry = async_get_entity_registry(hass)

    entities = set(hass.states.async_entity_ids())

    rex = re.compile(
        r"^sensor\.shopping_list_with_grocy_polling_product_v1_.+|switch\.shoppinglistwithgrocy_pause_update|binary_sensor\.shoppinglistwithgrocy_update_in_progress$"
    )

    entities_to_remove = {
        entity_id
        for entity_id in entities
        if rex.match(entity_id)
        and hass.states.get(entity_id)
        and hass.states.get(entity_id).attributes.get("restored", False)
    }

    if entities_to_remove:
        LOGGER.info("ðŸ—‘ï¸ Deleting %d restored entities", len(entities_to_remove))

        for entity_id in entities_to_remove:
            entity_entry = entity_registry.async_get(entity_id)
            if entity_entry:
                LOGGER.info("ðŸ—‘ï¸ Permanent deletion of the entity: %s", entity_id)
                entity_registry.async_remove(entity_id)
            else:
                LOGGER.warning(
                    "Unable to delete %s, entity does not exist in registry",
                    entity_id,
                )
        LOGGER.info("Deletion completed, coordinator launched")

        await asyncio.sleep(2)

        return True

    return False


async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Migrate old entry."""
    LOGGER.debug("Migrating from version %s", config_entry.version)

    if config_entry.version == 1:
        unique_id = str(uuid.uuid4())

        v2_options: ConfigEntry = {**config_entry.options}
        if v2_options:
            v2_options["unique_id"] = unique_id

        v2_data: ConfigEntry = {**config_entry.data}
        v2_data["unique_id"] = unique_id

        hass.config_entries.async_update_entry(
            config_entry, data=v2_data, options=v2_options, version=2
        )

    if config_entry.version == 2:
        v2_options: ConfigEntry = {**config_entry.options}
        if v2_options:
            v2_options["adding_images"] = True

        v2_data: ConfigEntry = {**config_entry.data}
        v2_data["adding_images"] = True

        hass.config_entries.async_update_entry(
            config_entry, data=v2_data, options=v2_options, version=3
        )

    if config_entry.version == 3:
        v2_options: ConfigEntry = {**config_entry.options}
        if v2_options:
            if v2_options.get("adding_images"):
                v2_options["image_download_size"] = DEFAULT_IMAGE_DOWNLOAD_SIZE
            else:
                v2_options["image_download_size"] = 0
            v2_options.pop("adding_images")

        v2_data: ConfigEntry = {**config_entry.data}
        if v2_data["adding_images"]:
            v2_data["image_download_size"] = DEFAULT_IMAGE_DOWNLOAD_SIZE
        else:
            v2_data["image_download_size"] = 0
        v2_data.pop("adding_images")

        hass.config_entries.async_update_entry(
            config_entry, data=v2_data, options=v2_options, version=4
        )

    if config_entry.version in {4, 5, 6}:
        hass.config_entries.async_update_entry(config_entry, version=7)
        try:
            await asyncio.wait_for(hass.async_block_till_done(), timeout=10)
        except asyncio.TimeoutError:
            LOGGER.warning("Migration took too long, continuing without blocking.")

    if config_entry.version in {7, 8, 9}:
        hass.config_entries.async_update_entry(config_entry, version=10)
        try:
            await asyncio.wait_for(hass.async_block_till_done(), timeout=10)
        except asyncio.TimeoutError:
            LOGGER.warning("Migration took too long, continuing without blocking.")

    LOGGER.info("Migration to version %s successful", config_entry.version)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry):
    """Unload Shopping List with Grocy integration."""
    LOGGER.info("Unloading Shopping List with Grocy...")
    # Must happen before the first entity is removed.
    hass.states.async_set(RELOADING_STATE, "on")

    domain_data = hass.data.get(DOMAIN, {})

    try:
        coordinator = domain_data.get(entry.entry_id)
        if coordinator:
            await coordinator.async_shutdown()

        retry_handles = domain_data.get("todo_retry_handles", {})
        retry_handle = retry_handles.pop(entry.entry_id, None)
        if retry_handle:
            retry_handle()

        await async_unload_frontend(hass)
    except Exception as e:
        LOGGER.error("Failed during integration pre-unload cleanup: %s", str(e))

    unload_ok = all(
        await asyncio.gather(
            *[
                hass.config_entries.async_forward_entry_unload(entry, platform)
                for platform in PLATFORMS
            ]
        )
    )

    if unload_ok:
        async_unload_services(hass)
        domain_data.pop(entry.entry_id, None)
        instances = domain_data.get("instances")
        if isinstance(instances, dict):
            instances.clear()
        entities = domain_data.get("entities")
        if isinstance(entities, dict):
            entities.clear()
        domain_data.pop("todo_retry_handles", None)
        hass.data.pop(DOMAIN, None)
    else:
        hass.states.async_set(RELOADING_STATE, "off")

    return unload_ok


async def async_update_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload only for heavy config changes; apply light flags live."""
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if coordinator is None:
        await hass.config_entries.async_reload(entry.entry_id)
        return

    old_config = getattr(coordinator, "_config", {})
    new_config = {**entry.data, **(entry.options or {})}

    live_update_keys = {
        CONF_REFRESH_AFTER_ADD_PRODUCT,
        CONF_REFRESH_AFTER_REMOVE_PRODUCT,
    }

    changed_keys = {
        key
        for key in set(old_config) | set(new_config)
        if old_config.get(key) != new_config.get(key)
    }

    if not changed_keys:
        LOGGER.debug("Options saved without changes for %s; skipping reload", entry.entry_id)
        return

    if changed_keys and changed_keys.issubset(live_update_keys):
        coordinator.apply_runtime_config(entry)
        LOGGER.debug(
            "Applied config changes without reload for %s: %s",
            entry.entry_id,
            ", ".join(sorted(changed_keys)),
        )
        return

    live_runtime_keys = {
        "api_key",
        "api_url",
        "disable_notifications",
        "disable_timeout",
        "enable_bidirectional_sync",
        "unique_id",
        "verify_ssl",
        CONF_ANALYSIS_SETTINGS,
        CONF_POLL_INTERVAL_SECONDS,
        CONF_REQUEST_SPACING_MS,
        CONF_SELECTION_CRITERIA,
    }
    live_image_keys = {
        "image_download_size",
        CONF_IMAGE_REFRESH_MODE,
        CONF_IMAGE_REFRESH_INTERVAL_HOURS,
        CONF_IMAGE_REFRESH_TIME,
    }

    if changed_keys.issubset(live_update_keys | live_runtime_keys | live_image_keys):
        coordinator.apply_runtime_config(entry)
        if changed_keys & live_image_keys:
            await coordinator.async_setup_image_schedule()
        LOGGER.debug(
            "Applied runtime config changes without reload for %s: %s",
            entry.entry_id,
            ", ".join(sorted(changed_keys)),
        )
        return

    await hass.config_entries.async_reload(entry.entry_id)
