"""Inspect public EC2 network metadata without retrieving or displaying IAM credentials."""
import json
from urllib.error import HTTPError
from urllib.request import Request, urlopen

BASE = "http://169.254.169.254/latest/"


def main():
    token_request = Request(BASE + "api/token", method="PUT",
                            headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"})
    with urlopen(token_request, timeout=5) as response:
        token = response.read().decode()

    def get(path):
        request = Request(BASE + path, headers={"X-aws-ec2-metadata-token": token})
        try:
            with urlopen(request, timeout=5) as response:
                return response.read().decode()
        except HTTPError as error:
            if error.code == 404:
                return None
            raise

    identity = json.loads(get("dynamic/instance-identity/document"))
    print(json.dumps({
        "instance_id": identity["instanceId"], "region": identity["region"],
        "public_hostname": get("meta-data/public-hostname"),
        "security_groups": get("meta-data/security-groups"),
        "iam_role_names": get("meta-data/iam/security-credentials/"),
    }, indent=2))


if __name__ == "__main__":
    main()
