"""Offline contract export. Uses test settings and never connects to DB/SMTP."""
import argparse
import json
from pathlib import Path
import secrets
from auth.email_sender import FakeEmailSender
from .app import create_app
from .config import APISettings


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('output',type=Path)
    parser.add_argument('--privacy',action='store_true',help='Export only the account Privacy paths')
    args=parser.parse_args()
    settings=APISettings(database=Path('/nonexistent-contract-only.sqlite3'),secret=secrets.token_bytes(32),
                         environment='test',web_privacy_enabled=args.privacy)
    schema=create_app(settings,sender=FakeEmailSender()).openapi()
    if args.privacy:
        schema['info']={'title':'Wish Web Consent API','version':'1.0C'}
        schema['paths']={key:value for key,value in schema['paths'].items()
                         if key.startswith('/api/v1/account/privacy/')}
        schemas=schema['components']['schemas']
        used=set()

        def collect(value):
            if isinstance(value,dict):
                for key,item in value.items():
                    if key == '$ref' and item.startswith('#/components/schemas/'):
                        name=item.rsplit('/',1)[-1]
                        if name not in used:
                            used.add(name)
                            collect(schemas[name])
                    elif key != '$ref':
                        collect(item)
            elif isinstance(value,list):
                for item in value:
                    collect(item)

        collect(schema['paths'])
        schema['components']['schemas']={key:value for key,value in schemas.items() if key in used}
        schema['components']['securitySchemes'].pop('preauthCookie')
    args.output.write_text(json.dumps(schema,ensure_ascii=False,indent=2)+'\n')


if __name__=='__main__':main()
