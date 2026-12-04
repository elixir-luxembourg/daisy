import pytest

from core.management.commands.load_initial_data import Command
from core.models import DocumentType


@pytest.mark.django_db
def test_create_document_types_does_not_delete_existing_types():
    custom_type = DocumentType.objects.create(name="Custom Type")

    Command.create_document_types()

    assert DocumentType.objects.filter(pk=custom_type.pk).exists()


@pytest.mark.django_db
def test_create_document_types_handles_duplicate_names():
    DocumentType.objects.create(name="Other")
    DocumentType.objects.create(name="Other")
    count_before = DocumentType.objects.filter(name="Other").count()

    Command.create_document_types()

    assert DocumentType.objects.filter(name="Other").count() == count_before
