"""Select platform for Electrolux AC — generated from the capability classifier.

A capability with a multi-value (>2) ``readwrite`` value set that climate does
not consume classifies as :class:`EntityKind.SELECT`. YI09F exposes
``flapPosition`` (7 ``POSITION_*`` values); the Frigidaire fixture has none.

Two representation quirks are handled per entity:

* HA options must be slugs, so we expose the lowercased value keys
  (``position_0`` …). A map back to the original API token drives writes.
* ``flapPosition`` is declared ``type: number`` yet carries ``POSITION_N``
  tokens, and the device *reports* the bare int (``0``). So the read path
  coerces the reported value to an int and matches it against the coerced
  option index, and the write path sends the int index for numeric-typed caps
  (the raw token otherwise).

Moving the vane: the Developer API rejects every ``flapPosition`` write on the
YI09F (500 for an int, 406 for a string). When the Electrolux account login is
set in the options, writes go through the app backend instead, as the ONE app
does: the value as a string (``"4"``). The extra "Air direction" select mirrors
the app's control — fixed 1..6, or swing wide/up/middle/down.
"""
from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .capabilities import EntityKind, classify_capability, coerce_value, snake_case
from .const import PROP_FLAP_OSCILLATE, PROP_FLAP_POSITION, SWING_RANGES
from .coordinator import ElectroluxCoordinator
from .entity import ElectroluxEntity
from .models import ElectroluxConfigEntry


def build_selects(
    coordinator: ElectroluxCoordinator, appliance_id: str
) -> list[SelectEntity]:
    caps = coordinator.data[appliance_id].capabilities
    reported = coordinator.data[appliance_id].reported
    selects: list[SelectEntity] = []
    for name, cap in caps.items():
        kind, spec = classify_capability(name, cap)
        if kind is EntityKind.SELECT:
            # R3: a phantom control (classifies as a select but is never in the
            # reported state) has no valid read/write target — skip it.
            if name not in reported:
                continue
            selects.append(ElectroluxSelect(coordinator, appliance_id, name, cap, spec))
    air = build_air_direction(coordinator, appliance_id)
    if air is not None:
        selects.append(air)
    return selects


def _positions(cap: dict) -> list[int]:
    out = []
    for token in cap.get("values", {}):
        index = coerce_value(token)
        if isinstance(index, int):
            out.append(index)
    return sorted(out)


def build_air_direction(
    coordinator: ElectroluxCoordinator, appliance_id: str
) -> SelectEntity | None:
    """The app-style "Air direction" control, when the appliance has both a
    vane position and an oscillate switch."""
    caps = coordinator.data[appliance_id].capabilities
    reported = coordinator.data[appliance_id].reported
    pos_cap = caps.get(PROP_FLAP_POSITION)
    osc_cap = caps.get(PROP_FLAP_OSCILLATE)
    if not pos_cap or not osc_cap:
        return None
    if pos_cap.get("access") != "readwrite" or osc_cap.get("access") != "readwrite":
        return None
    if PROP_FLAP_POSITION not in reported or PROP_FLAP_OSCILLATE not in reported:
        return None
    positions = _positions(pos_cap)
    fixed = [p for p in positions if p >= 1]
    ranges = {k: v for k, v in SWING_RANGES.items() if v in positions}
    if not fixed and not ranges:
        return None
    return ElectroluxAirDirection(coordinator, appliance_id, fixed, ranges)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ElectroluxConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(
        e for aid in coordinator.data for e in build_selects(coordinator, aid)
    )


class ElectroluxSelect(ElectroluxEntity, SelectEntity):
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator, appliance_id, prop: str, cap: dict, spec: dict) -> None:
        super().__init__(coordinator, appliance_id)
        self._prop = prop
        key = snake_case(prop)
        self._attr_translation_key = key
        self._attr_unique_id = f"{appliance_id}_{key}"
        self._attr_options = spec["values"]
        # Map each lowercased option slug back to the raw API value key.
        self._option_to_token: dict[str, str] = {
            token.lower(): token for token in cap.get("values", {})
        }
        # A capability declared type=number (e.g. flapPosition) is written with
        # the int index; a plain string enum is written with the raw token.
        self._numeric = cap.get("type") == "number"

    @property
    def current_option(self) -> str | None:
        raw = self.appliance.reported.get(self._prop)
        if raw is None:
            return None
        # Direct token match (e.g. reported "POSITION_3").
        token = str(raw)
        if token.lower() in self._option_to_token:
            return token.lower()
        # Coerce-tolerant match: reported bare int 3 <-> POSITION_3.
        coerced = coerce_value(raw)
        if coerced is not None:
            for option, tok in self._option_to_token.items():
                if coerce_value(tok) == coerced:
                    return option
        return None

    async def async_select_option(self, option: str) -> None:
        token = self._option_to_token.get(option, option)
        if self._numeric:
            index = coerce_value(token)
            value = index if index is not None else token
        else:
            value = token
        if self._prop == PROP_FLAP_POSITION and self.coordinator.ocp is not None:
            # The app sends the vane position as text; the Developer API
            # cannot (see the module docstring).
            await self.coordinator.async_send_app_commands(
                self._appliance_id, [{self._prop: str(value)}], {self._prop: value}
            )
            return
        await self.coordinator.async_send_command(
            self._appliance_id, {self._prop: value}
        )


class ElectroluxAirDirection(ElectroluxEntity, SelectEntity):
    """Fixed position 1..N or a swing range, like the ONE app.

    Options: ``fixed_1``..``fixed_6`` (oscillate OFF + position N) and
    ``swing_wide``/``swing_up``/``swing_middle``/``swing_down`` (oscillate ON
    + position 0/1/2/3). Needs the Electrolux account login (options).
    """

    _attr_translation_key = "air_direction"

    def __init__(
        self,
        coordinator: ElectroluxCoordinator,
        appliance_id: str,
        fixed: list[int],
        ranges: dict[str, int],
    ) -> None:
        super().__init__(coordinator, appliance_id)
        self._attr_unique_id = f"{appliance_id}_air_direction"
        self._targets: dict[str, tuple[str, int]] = {
            f"fixed_{p}": ("OFF", p) for p in fixed
        }
        self._targets.update({k: ("ON", v) for k, v in ranges.items()})
        self._attr_options = list(self._targets)

    @property
    def current_option(self) -> str | None:
        reported = self.appliance.reported
        oscillate = str(reported.get(PROP_FLAP_OSCILLATE, "")).upper()
        position = coerce_value(reported.get(PROP_FLAP_POSITION))
        if position is None:
            return None
        for option, (osc, pos) in self._targets.items():
            if osc == oscillate and pos == position:
                return option
        return None

    async def async_select_option(self, option: str) -> None:
        oscillate, position = self._targets[option]
        # Same order as the app: oscillate first, then the position as text.
        await self.coordinator.async_send_app_commands(
            self._appliance_id,
            [{PROP_FLAP_OSCILLATE: oscillate}, {PROP_FLAP_POSITION: str(position)}],
            {PROP_FLAP_OSCILLATE: oscillate, PROP_FLAP_POSITION: position},
        )
