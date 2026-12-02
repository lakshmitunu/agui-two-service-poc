#!/usr/bin/env python3
"""
aws_version.py - Step 2: read the deployed version of a service from AWS.

Supports Lambda and EKS. Needs only boto3 (pip install boto3); the Kubernetes API
is called directly over HTTPS with an EKS token, so no kubectl / kubernetes package.

Usage
-----
  ./aws_version.py my-service --type lambda --region us-east-1 --profile dev
  ./aws_version.py my-service --type eks --cluster my-cluster --namespace payments
  ./aws_version.py my-service --type eks --region us-east-1        # searches all clusters (slow)
  ./aws_version.py my-service --type lambda --format json

How the "version" is decided
----------------------------
AWS has no single "app version" field, so an ordered list of SOURCES is tried and the
first hit wins. All raw facts are also printed so you can see what was available.

  Lambda sources (default: env:APP_VERSION,tag:version,image-tag,alias:live,description)
    env:<NAME>     environment variable           tag:<KEY>    function tag
    image-tag      tag of the container image     alias:<NAME> alias's description (or its function version)
    description    function description
  EKS sources (default: label:app.kubernetes.io/version,image-tag)
    label:<KEY>    deployment label               annotation:<KEY>  deployment annotation
    image-tag      tag of the container image

Settings (env var | CLI flag | default)
  AWS_PROFILE        | --profile      | default credential chain
  AWS_REGION         | --region       | profile / AWS_DEFAULT_REGION
  EKS_CLUSTER        | --cluster      | (none: search every cluster in the region)
  EKS_NAMESPACE      | --namespace    | (none: search every namespace)
  VERSION_SOURCES    | --sources      | per type, see above
  K8S_CONTAINER      | --container    | container named like the service, else the first
  OUTPUT_FORMAT      | --format       | table  (table | json)
                     | --debug        | log what is being called to stderr

Exit codes: 0 found, 1 error, 2 service found but no version source matched.

Permissions: lambda:GetFunction (+ lambda:GetAlias for alias sources); for EKS
eks:ListClusters, eks:DescribeCluster, and the IAM role must be mapped to a Kubernetes
RBAC role allowed to `get/list deployments` (EKS access entry or aws-auth).
"""

import argparse
import base64
import json
import os
import re
import ssl
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request

try:
    import boto3
    from botocore.exceptions import BotoCoreError, ClientError
    from botocore.signers import RequestSigner
except ImportError:  # pragma: no cover
    sys.exit("error: boto3 is required: pip install boto3")

DEFAULT_SOURCES = {
    "lambda": "env:APP_VERSION,tag:version,image-tag,alias:live,description",
    "eks": "label:app.kubernetes.io/version,image-tag",
}


class AwsVersionError(Exception):
    pass


def log(debug, *a):
    if debug:
        print(*a, file=sys.stderr)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def image_tag(image):
    """'repo/name:1.4.2@sha256:abc' -> '1.4.2'; no tag -> digest or ''."""
    if not image:
        return ""
    name, _, digest = image.partition("@")
    last = name.rsplit("/", 1)[-1]
    if ":" in last:
        return last.rsplit(":", 1)[1]
    return digest  # digest only (or empty)


def csv_list(v):
    return [p.strip() for p in (v or "").split(",") if p.strip()]


def pick_version(sources, lookup):
    """First source in order that `lookup(source)` resolves to a non-empty value."""
    for src in sources:
        val = lookup(src)
        if val:
            return str(val), src
    return "", ""


# --------------------------------------------------------------------------- #
# Lambda
# --------------------------------------------------------------------------- #
def lambda_version(session, name, sources, debug=False):
    lam = session.client("lambda")
    log(debug, f"lambda.get_function({name})")
    try:
        data = lam.get_function(FunctionName=name)
    except ClientError as e:
        code = e.response["Error"]["Code"]
        if code == "ResourceNotFoundException":
            raise AwsVersionError(f"Lambda function '{name}' not found in region "
                                  f"{session.region_name}. Check name/region/account.")
        raise AwsVersionError(f"Lambda error ({code}): {e.response['Error']['Message']}")

    cfg = data["Configuration"]
    env = (cfg.get("Environment") or {}).get("Variables") or {}
    tags = data.get("Tags") or {}
    image = (data.get("Code") or {}).get("ImageUri") or cfg.get("ImageUri") or ""
    alias_cache = {}

    def alias(aname):
        if aname not in alias_cache:
            try:
                log(debug, f"lambda.get_alias({name}, {aname})")
                alias_cache[aname] = lam.get_alias(FunctionName=name, Name=aname)
            except ClientError:
                alias_cache[aname] = {}
        return alias_cache[aname]

    def lookup(src):
        kind, _, arg = src.partition(":")
        if kind == "env":
            return env.get(arg)
        if kind == "tag":
            return tags.get(arg)
        if kind == "image-tag":
            return image_tag(image)
        if kind == "alias":
            a = alias(arg)
            return a.get("Description") or a.get("FunctionVersion")
        if kind == "description":
            return cfg.get("Description")
        return None

    version, source = pick_version(sources, lookup)
    facts = {
        "Function": cfg.get("FunctionName"),
        "Runtime/Package": cfg.get("Runtime") or cfg.get("PackageType"),
        "Lambda version": cfg.get("Version"),
        "Image": image or None,
        "Last modified": cfg.get("LastModified"),
        "Code SHA256": cfg.get("CodeSha256"),
        "Description": cfg.get("Description") or None,
        "Tags": ", ".join(f"{k}={v}" for k, v in tags.items()) or None,
        "Env var names": ", ".join(sorted(env)) or None,  # names only; values may be secrets
    }
    return {"type": "lambda", "service": name, "region": session.region_name,
            "version": version, "source": source, "facts": facts}


# --------------------------------------------------------------------------- #
# EKS (EKS token + direct Kubernetes API calls)
# --------------------------------------------------------------------------- #
def eks_token(session, cluster, region):
    """Same token `aws eks get-token` produces: presigned STS GetCallerIdentity."""
    sts = session.client("sts", region_name=region)
    signer = RequestSigner(sts.meta.service_model.service_id, region, "sts", "v4",
                           session.get_credentials(), session.events)
    params = {"method": "GET", "body": {}, "context": {},
              "url": f"https://sts.{region}.amazonaws.com/?Action=GetCallerIdentity&Version=2011-06-15",
              "headers": {"x-k8s-aws-id": cluster}}
    url = signer.generate_presigned_url(params, region_name=region, expires_in=60, operation_name="")
    return "k8s-aws-v1." + base64.urlsafe_b64encode(url.encode()).decode().rstrip("=")


class Kube:
    def __init__(self, endpoint, token, ca_pem_b64=None, debug=False):
        self.endpoint = endpoint.rstrip("/")
        self.token = token
        self.debug = debug
        self.ctx = None
        self._ca_file = None
        if self.endpoint.startswith("https"):
            if ca_pem_b64:
                f = tempfile.NamedTemporaryFile("wb", suffix=".pem", delete=False)
                f.write(base64.b64decode(ca_pem_b64))
                f.close()
                self._ca_file = f.name
                self.ctx = ssl.create_default_context(cafile=f.name)
            else:
                self.ctx = ssl.create_default_context()

    def close(self):
        if self._ca_file:
            try:
                os.unlink(self._ca_file)
            except OSError:
                pass

    def get(self, path, params=None):
        url = self.endpoint + path + ("?" + urllib.parse.urlencode(params) if params else "")
        log(self.debug, "GET", url)
        req = urllib.request.Request(url, headers={"Authorization": "Bearer " + self.token,
                                                   "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30, context=self.ctx) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:300]
            if e.code in (401, 403):
                raise AwsVersionError(
                    f"Kubernetes rejected access (HTTP {e.code}). Your IAM identity must be mapped "
                    f"to a Kubernetes role that can list deployments (EKS access entry / aws-auth). {body}")
            raise AwsVersionError(f"Kubernetes API HTTP {e.code}: {body}")
        except (urllib.error.URLError, TimeoutError) as e:
            raise AwsVersionError(f"Cannot reach the cluster endpoint: {e}")


def find_deployment(kube, name, namespace):
    if namespace:
        try:
            return kube.get(f"/apis/apps/v1/namespaces/{namespace}/deployments/{name}")
        except AwsVersionError as e:
            if "HTTP 404" in str(e):
                return None
            raise
    items = kube.get("/apis/apps/v1/deployments",
                     {"fieldSelector": f"metadata.name={name}"}).get("items", [])
    if len(items) > 1:
        spots = ", ".join(i["metadata"]["namespace"] for i in items)
        raise AwsVersionError(f"Deployment '{name}' exists in several namespaces ({spots}); "
                              f"pass --namespace.")
    return items[0] if items else None


def eks_version(session, name, sources, cluster=None, namespace=None, container=None, debug=False):
    eks = session.client("eks")
    region = session.region_name
    try:
        clusters = [cluster] if cluster else eks.list_clusters()["clusters"]
        log(debug, f"clusters to check: {clusters}")
        for cname in clusters:
            info = eks.describe_cluster(name=cname)["cluster"]
            kube = Kube(info["endpoint"], eks_token(session, cname, region),
                        (info.get("certificateAuthority") or {}).get("data"), debug)
            try:
                dep = find_deployment(kube, name, namespace)
            finally:
                kube.close()
            if dep:
                return _eks_result(dep, cname, region, name, sources, container)
    except ClientError as e:
        raise AwsVersionError(f"EKS error ({e.response['Error']['Code']}): "
                              f"{e.response['Error']['Message']}")
    where = f"cluster '{cluster}'" if cluster else f"{len(clusters)} cluster(s) in {region}"
    ns = f" namespace '{namespace}'" if namespace else ""
    raise AwsVersionError(f"Deployment '{name}' not found in {where}{ns}.")


def _eks_result(dep, cluster, region, name, sources, container):
    meta, spec = dep["metadata"], dep["spec"]["template"]["spec"]
    labels, annotations = meta.get("labels") or {}, meta.get("annotations") or {}
    containers = spec.get("containers", [])
    chosen = next((c for c in containers if c["name"] == container), None) if container else None
    chosen = chosen or next((c for c in containers if c["name"] == name), None) \
        or (containers[0] if containers else {})
    image = chosen.get("image", "")

    def lookup(src):
        kind, _, arg = src.partition(":")
        if kind == "label":
            return labels.get(arg) or (dep["spec"]["template"]["metadata"].get("labels") or {}).get(arg)
        if kind == "annotation":
            return annotations.get(arg)
        if kind == "image-tag":
            return image_tag(image)
        return None

    version, source = pick_version(sources, lookup)
    status = dep.get("status") or {}
    facts = {
        "Cluster": cluster,
        "Namespace": meta.get("namespace"),
        "Deployment": meta.get("name"),
        "Container": chosen.get("name"),
        "Image": image,
        "Other containers": ", ".join(f"{c['name']}={c.get('image')}" for c in containers
                                      if c is not chosen) or None,
        "Replicas ready": f"{status.get('readyReplicas', 0)}/{status.get('replicas', 0)}",
        "Created": meta.get("creationTimestamp"),
    }
    return {"type": "eks", "service": name, "region": region,
            "version": version, "source": source, "facts": facts}


# --------------------------------------------------------------------------- #
# Output + CLI
# --------------------------------------------------------------------------- #
def render_table(res):
    rows = [("Service", res["service"]), ("Type", res["type"]), ("Region", res["region"]),
            ("VERSION", res["version"] or "(not found)"),
            ("Version source", res["source"] or "-")]
    rows += [(k, v) for k, v in res["facts"].items() if v]
    w = max(len(k) for k, _ in rows)
    return "\n".join(f"{k.ljust(w)}  {v}" for k, v in rows)


def parse_args(argv):
    e = os.environ.get
    p = argparse.ArgumentParser(description="Read a service's deployed version from AWS (Lambda / EKS).")
    p.add_argument("service", help="Lambda function name, or Kubernetes deployment name")
    p.add_argument("--type", choices=("lambda", "eks"), required=True)
    p.add_argument("--profile", default=e("AWS_PROFILE"), help="AWS profile [AWS_PROFILE]")
    p.add_argument("--region", default=e("AWS_REGION") or e("AWS_DEFAULT_REGION"), help="[AWS_REGION]")
    p.add_argument("--cluster", default=e("EKS_CLUSTER"), help="EKS cluster name [EKS_CLUSTER]")
    p.add_argument("--namespace", default=e("EKS_NAMESPACE"), help="K8s namespace [EKS_NAMESPACE]")
    p.add_argument("--container", default=e("K8S_CONTAINER"), help="container name [K8S_CONTAINER]")
    p.add_argument("--sources", default=e("VERSION_SOURCES"),
                   help="ordered version sources, comma separated [VERSION_SOURCES] (see --help header)")
    p.add_argument("--format", choices=("table", "json"), default=e("OUTPUT_FORMAT", "table"))
    p.add_argument("--debug", action="store_true")
    return p.parse_args(argv)


def main(argv=None):
    a = parse_args(argv)
    sources = csv_list(a.sources or DEFAULT_SOURCES[a.type])
    try:
        session = boto3.Session(profile_name=a.profile, region_name=a.region)
        if not session.region_name:
            raise AwsVersionError("No region: pass --region or set AWS_REGION.")
        if a.type == "lambda":
            res = lambda_version(session, a.service, sources, a.debug)
        else:
            res = eks_version(session, a.service, sources, a.cluster, a.namespace, a.container, a.debug)
    except AwsVersionError as e:
        sys.exit(f"error: {e}")
    except BotoCoreError as e:  # no credentials, bad profile, network
        sys.exit(f"error: AWS: {e}")

    print(json.dumps(res, indent=2) if a.format == "json" else render_table(res))
    if not res["version"]:
        print(f"warning: no version found using sources: {', '.join(sources)}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
