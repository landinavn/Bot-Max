"""Bounded, read-only TEST inventory. No lookup by URLs, paths or free text."""
from dataclasses import dataclass, field

from privacy.errors import InvalidPrivacyInput, PrivacyAccessDenied
from privacy.models import Subject

from .models import Material, Selection


MAX_MATERIALS = 128


@dataclass(frozen=True)
class TestInventory:
    materials: tuple[Material, ...] = field(repr=False)

    # Keep pytest from treating this data model as a test class.
    __test__ = False

    def __post_init__(self):
        if (not isinstance(self.materials, tuple) or len(self.materials) > MAX_MATERIALS
                or any(not isinstance(row, Material) for row in self.materials)
                or len({row.ref for row in self.materials}) != len(self.materials)):
            raise InvalidPrivacyInput('Invalid or unbounded TEST inventory.')

    def select(self, subject: Subject, selection: Selection):
        if selection.material_ref is not None:
            for row in self.materials:
                if row.ref == selection.material_ref and row.owner == subject:
                    return (row,)
            # Same result for absent, unknown and other subjects' materials.
            raise PrivacyAccessDenied('Material is not available to this subject.')
        return tuple(row for row in self.materials
                     if row.owner == subject and selection.scope.includes(row.category))

    def references(self, subject, row):
        """Return only same-owner edges and a flag for any unresolved edge."""
        by_ref = {item.ref: item for item in self.materials}
        refs = set(row.dependencies)
        refs.update(item.ref for item in self.materials if row.ref in item.dependencies)
        own = tuple(sorted(ref for ref in refs if ref in by_ref and by_ref[ref].owner == subject))
        return own, len(own) != len(refs)
