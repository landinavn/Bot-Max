"""Install a separately approved linking document using the existing registry."""
import argparse
from pathlib import Path

from privacy.documents import DocumentRegistry, LinkingDocumentKind
from privacy.repository import WorkingPrivacyRepository


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('registry', type=Path)
    parser.add_argument('document', type=Path)
    parser.add_argument('version')
    parser.add_argument('sha256')
    parser.add_argument('--activate', action='store_true')
    args = parser.parse_args()
    registry = DocumentRegistry(WorkingPrivacyRepository(args.registry))
    document, = registry.install_approved([(LinkingDocumentKind.TERMS, args.version, 'ru', args.sha256,
                                            args.document.read_bytes().decode('utf-8'))],
                                          activate=args.activate)
    print(document.reference.document_id, document.reference.version, document.reference.sha256, document.status)


if __name__ == '__main__':
    main()
