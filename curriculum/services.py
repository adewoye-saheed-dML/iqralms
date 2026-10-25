from .models import LearningMaterial, MaterialType

DEFAULT_QURAN_MUSHAF_TITLE = "The Holy Quran Mushaf (المصحف الشريف)"
DEFAULT_QURAN_MUSHAF_IDENTIFIER = "quran-mushaf-complete"
DEFAULT_QURAN_MUSHAF_DESCRIPTION = (
    "Complete 114 Surahs of the Holy Quran in Uthmani script with Ayah navigation, "
    "tajweed markers, and recitation reader for classes."
)


def ensure_default_quran_mushaf(organization) -> LearningMaterial:
    """Ensure that the organization has the default Holy Quran Mushaf available in its learning materials.

    By default, every academy must provide a complete Quran Mushaf for teaching students,
    alongside any custom books or curriculum materials uploaded by the academy.
    """
    material, _ = LearningMaterial.objects.get_or_create(
        organization=organization,
        content_text=DEFAULT_QURAN_MUSHAF_IDENTIFIER,
        defaults={
            "title": DEFAULT_QURAN_MUSHAF_TITLE,
            "description": DEFAULT_QURAN_MUSHAF_DESCRIPTION,
            "material_type": MaterialType.BOOK,
            "track": None,
            "level": None,
            "is_active": True,
            "uploaded_by": None,
        },
    )
    return material
