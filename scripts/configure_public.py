"""Set public HTTPS contact/hostname without replacing existing application credentials."""
import argparse
import os
from pathlib import Path
import re
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--email", required=True)
    parser.add_argument("--hostname", required=True)
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", args.email):
        parser.error("Expected a contact email without whitespace")
    if not re.fullmatch(r"[a-z0-9]+(?:[a-z0-9.-]*[a-z0-9])?", args.hostname):
        parser.error("Expected a lowercase DNS hostname")
    replacements = {"SIVAY_PUBLIC_HOST": args.hostname, "SIVAY_ACME_EMAIL": args.email}
    lines = [line for line in args.env_file.read_text().splitlines()
             if line.partition("=")[0] not in replacements]
    lines += [f"{key}={value}" for key, value in replacements.items()]
    with tempfile.NamedTemporaryFile(mode="w", dir=args.env_file.parent, delete=False) as output:
        temporary = Path(output.name)
        output.write("\n".join(lines) + "\n")
    os.chmod(temporary, 0o600)
    temporary.replace(args.env_file)
    print("Public HTTPS settings updated; application credentials preserved.")


if __name__ == "__main__":
    main()
