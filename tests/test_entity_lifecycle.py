"""Entity classes apply an entity_id change in place.

Since core 2026.11 an entity_id change is applied in place, but an entity
class of a custom integration that implements async_added_to_hass (or one of
the other add or remove hooks) is still removed and re-added until it also
implements async_entity_id_changed. That fallback ends in 2027.11. The check
uses core's own predicate for the fallback.

Requires homeassistant and aiophyn; skipped otherwise.
"""
import inspect

import pytest

pytest.importorskip("homeassistant")
pytest.importorskip("aiophyn")

from homeassistant.helpers.entity import (  # noqa: E402
    Entity,
    _entity_class_requires_readd,
)

from custom_components.phyn.entities import base, pp, pw  # noqa: E402

ENTITY_CLASSES = sorted(
    {
        cls
        for module in (base, pp, pw)
        for _name, cls in inspect.getmembers(module, inspect.isclass)
        if issubclass(cls, base.PhynEntity) and cls.__module__ == module.__name__
    },
    key=lambda cls: cls.__qualname__,
)


def test_every_entity_class_is_found():
    """Guard against the collection above silently finding nothing."""
    assert base.PhynEntity in ENTITY_CLASSES
    assert base.PhynAlertEvent in ENTITY_CLASSES
    assert all(issubclass(cls, Entity) for cls in ENTITY_CLASSES)


@pytest.mark.parametrize("entity_class", ENTITY_CLASSES, ids=lambda cls: cls.__qualname__)
def test_entity_id_change_applies_in_place(entity_class):
    """No entity class falls back to remove and re-add on an entity_id change."""
    assert not _entity_class_requires_readd(entity_class)
