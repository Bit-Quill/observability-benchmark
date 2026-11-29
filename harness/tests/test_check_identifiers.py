# SPDX-License-Identifier: Apache-2.0
"""tools/check_identifiers.py: each kind of environment identifier is found, and its placeholders and allowed forms
pass. The test values are built at run time (string concatenation), so this file itself has no identifier in it."""
import gzip
import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "tools" / "check_identifiers.py"

ACCT = "98765" + "4321098"                  # a 12-digit account id
ZERO = "0" * 12
IP = "11." + "22.33.44"                     # a public address
DOC_IP = "192.0." + "2.17"
DOMAIN = "search-" + "shop-logs-q7x2m4k9v1"
EC2 = "i-" + "0a1b2c3d4e5f60718"
INTERNAL = "wiki.example." + "corp"
SLACK = "team." + "slack" + ".com"
MAIL = "jane.doe" + "@" + "mail-host.io"


@pytest.fixture(scope="module")
def ci():
    spec = importlib.util.spec_from_file_location("check_identifiers", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def kinds(ci, line, ext=".py", prose=False):
    return [k for _, k, _ in ci.scan_line(line, ext, prose)]


@pytest.mark.parametrize("line, ext, prose, want", [
    ('role = "arn:aws:iam::%s:role/x"' % ACCT, ".py", False, ["arn"]),
    ("arn:aws:iam::%s:role/x" % ZERO, ".py", False, []),
    ("arn:aws:iam::<account>:role/x", ".py", False, []),
    ('"AccountId": "%s"' % ACCT, ".json", False, ["account-id"]),
    ("account_id: %s" % ACCT, ".yaml", False, ["account-id"]),
    ("--account-id %s" % ACCT, ".sh", False, ["account-id"]),
    (ACCT + ".dkr.ecr.us-west-2." + "amazonaws.com/app", ".sh", False, ["account-id"]),
    ("obench-data-%s" % ACCT, ".md", False, ["account-id"]),
    ('x = "%s"' % ACCT, ".py", False, ["account-id"]),
    ("the stack runs in %s today" % ACCT, ".md", True, ["account-id"]),
    ('<span data-v="%s">116 GB</span>' % ACCT, ".html", False, []),       # a byte count in a page
    ('"bytes": %s' % ACCT, ".json", False, []),                            # a number in data
    ("ratio 0.%s" % ACCT, ".md", True, []),                                 # a decimal fraction
    ("account <account>", ".md", True, []),
])
def test_account_ids(ci, line, ext, prose, want):
    assert kinds(ci, line, ext, prose) == want


@pytest.mark.parametrize("line, ext, want", [
    ("aws s3 cp x s3://" + "shop-logs-archive" + "/run/", ".sh", ["bucket"]),
    ('r = "arn:aws:s3:::' + "shop-logs-archive" + '/*"', ".py", ["bucket"]),
    ('"bucket": "' + "shop-logs-archive" + '"', ".json", ["bucket"]),
    ("DataBucket: " + "shop-logs-archive", ".yaml", ["bucket"]),
    ("--bucket " + "shop-logs-archive", ".sh", ["bucket"]),
    ("s3://<bucket>/run/", ".md", []),
    ("s3://%s/run/", ".py", []),
    ("s3://${BUCKET}/run/", ".sh", []),
    ("s3://{bucket}/run/", ".py", []),
    ("Bucket=self.bucket", ".py", []),                                     # a variable, not a name
    ("RestrictPublicBuckets: true", ".yaml", []),
    ("BucketName: !Sub obench-${AWS::AccountId}", ".yaml", []),
])
def test_buckets(ci, line, ext, want):
    assert kinds(ci, line, ext) == want


@pytest.mark.parametrize("value, want", [
    (EC2, ["resource-id"]),
    ("ami-" + "0123abcd", ["resource-id"]),
    ("vol-" + "0a1b2c3d4e5f60718", ["resource-id"]),
    ("eni-" + "0a1b2c3d", ["resource-id"]),
    ("sg-" + "0a1b2c3d4e5f60718", ["resource-id"]),
    ("subnet-" + "0a1b2c3d", ["resource-id"]),
    ("vpc-" + "0a1b2c3d", ["resource-id"]),
    ("snap-" + "0a1b2c3d4e5f60718", ["resource-id"]),
    ("i-" + "0" * 17, []),                                                  # all-zero placeholder
    ("subnet-...", []),
    ("vpc-x", []),
    ("i-ch1", []),
])
def test_resource_ids(ci, value, want):
    assert kinds(ci, "id: %s" % value, ".md") == want


@pytest.mark.parametrize("line, want", [
    ("connect to %s:9200" % IP, ["ipv4"]),
    ("http://%s/" % IP, ["ipv4"]),
    ("peer 10.0." + "1.5", ["ipv4"]),                                        # a private host address
    ("CidrIp: 10.0." + "1.5/32", ["ipv4"]),
    ("allow %s" % DOC_IP, []),
    ("198.51." + "100.7 and 203.0." + "113.9", []),
    ("CidrBlock: 10.80." + "0.0/16", []),                                    # a private network in a template
    ("listen 127.0." + "0.1 and 0.0." + "0.0/0", []),
    ("metadata 169.254." + "169.254", []),
    ("v26.10." + "2.103-stable", []),
    ("HeadlessChrome/149." + "0.0.0 Safari", []),
    ("300.1." + "1.1/32", []),                                               # not an address
    ("1.2.3." + "4.5", []),                                                  # five parts: a version
])
def test_ipv4(ci, line, want):
    assert kinds(ci, line, ".md") == want


@pytest.mark.parametrize("line, want", [
    ("https://" + DOMAIN + ".us-west-2.es." + "amazonaws.com", ["aws-endpoint"]),
    ("vpc-" + "shop-abc123.eu-west-1.es." + "amazonaws.com", ["aws-endpoint"]),
    ("shop-logs-archive.s3." + "amazonaws.com", ["aws-endpoint"]),
    ("ip-10-0-0-5.us-west-2.compute." + "internal", ["aws-endpoint"]),
    ("d1a2b3c4." + "cloudfront.net", ["aws-endpoint"]),
    ("abc." + "lambda-url.us-east-1.on." + "aws", ["aws-endpoint"]),
    ("Service: ec2." + "amazonaws.com", []),
    ("https://es.us-west-2." + "amazonaws.com", []),
    ("https://s3.dualstack.us-west-2." + "amazonaws.com", []),
    ("curl https://checkip." + "amazonaws.com", []),
    ("https://<domain>.us-west-2.es." + "amazonaws.com", []),
])
def test_aws_endpoints(ci, line, want):
    assert kinds(ci, line, ".md") == want


@pytest.mark.parametrize("line, want", [
    ("see https://%s/page" % INTERNAL, ["internal-host"]),
    ("posted in https://%s/archives/C1" % SLACK, ["internal-host"]),
    ("https://code." + "amazon" + ".com/packages/x", ["internal-host"]),
    ("https://x." + "a2z" + ".com/y", ["internal-host"]),
    ("https://w." + "amazon" + ".dev/y", ["internal-host"]),
    ("notes are in " + "bun" + "sho", ["internal-name"]),
    ("https://docs.aws." + "amazon" + ".com/opensearch-service/", []),        # public AWS documentation
    ("https://aws." + "amazon" + ".com/opensearch-service/pricing/", []),
    ("Copyright 2018 IBM Corp. All rights reserved.", []),
    ("os.path.join(root, name)", []),
])
def test_internal_hosts(ci, line, want):
    assert kinds(ci, line, ".md") == want


@pytest.mark.parametrize("line, want", [
    ("contact %s" % MAIL, ["email"]),
    ("Co-authored-by: Jane <%s>" % MAIL, ["email"]),
    ("dev" + "@" + "corp-mail.example", []),                                # reserved documentation domain
    ("you" + "@" + "example.com", []),
    ("systemctl start obench-campaign" + "@" + "run-02.service", []),       # a systemd unit instance
    ("ssh ubuntu" + "@" + "<host>", []),
    ("@dataclass", []),
])
def test_email(ci, line, want):
    assert kinds(ci, line, ".md") == want


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _run(repo, *args):
    return subprocess.run([sys.executable, str(repo / "tools" / "check_identifiers.py"), *args], cwd=repo,
                          capture_output=True, text=True)


@pytest.fixture
def repo(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    r = tmp_path / "r"
    (r / "tools").mkdir(parents=True)
    shutil.copy(SCRIPT, r / "tools" / "check_identifiers.py")
    (r / "tools" / "check_identifiers.allow").write_text(
        "# allowed\nfixtures/* | %s | a made-up address for this test\n" % IP.replace(".", "\\."))
    (r / "fixtures").mkdir()
    (r / "fixtures" / "a.txt").write_text("peer %s\n" % IP)
    (r / "README.md").write_text("Placeholders: <account>, s3://<bucket>/, %s.\n" % DOC_IP)
    _git(r, "init", "-q", "-b", "main")
    _git(r, "-c", "user.name=t", "-c", "user.email=t@example.com", "add", "-A")
    _git(r, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "base")
    return r


def _commit(repo, msg):
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", msg)


def test_clean_tree_and_allowlist(repo):
    r = _run(repo)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "identifier findings: 0 (allowed: 1)" in r.stdout


def test_tree_finding_prints_no_value(repo):
    (repo / "docs.md").write_text("ok\nThe domain is " + DOMAIN + ".us-west-2.es." + "amazonaws.com\n")
    _git(repo, "add", "-A")
    r = _run(repo)
    assert r.returncode == 1
    assert "docs.md:2:15: aws-endpoint" in r.stdout and DOMAIN not in r.stdout
    assert DOMAIN in _run(repo, "--values").stdout


def test_gzip_file_is_scanned(repo):
    (repo / "fixtures" / "page.html.gz").write_bytes(gzip.compress(("<p>%s</p>\n" % MAIL).encode()))
    _git(repo, "add", "-A")
    r = _run(repo)
    assert r.returncode == 1 and "fixtures/page.html.gz:1:4: email" in r.stdout


def test_binary_file_is_skipped(repo):
    (repo / "fixtures" / "x.bin").write_bytes(b"\0\1" + IP.encode() + b"\0")
    (repo / "data.bin").write_bytes(b"\0\1" + IP.encode() + b"\0")
    (repo / "untracked.md").write_text("peer %s\n" % IP)                   # not tracked: not scanned
    _git(repo, "add", "fixtures/x.bin", "data.bin")
    assert _run(repo).returncode == 0


def test_commit_range_lines_and_messages(repo):
    (repo / "notes.md").write_text("instance %s\n" % EC2)
    _commit(repo, "add notes")
    (repo / "notes.md").write_text("instance <instance-id>\n")
    _commit(repo, "remove the id from %s" % INTERNAL)
    head = _run(repo)
    assert head.returncode == 0, head.stdout          # the tree is clean again
    r = _run(repo, "--no-tree", "--commits", "HEAD~2..HEAD")
    assert r.returncode == 1
    out = r.stdout.splitlines()
    assert any(x.endswith("notes.md:1:10: resource-id") for x in out), out
    assert any("COMMIT_MSG:1:" in x and x.endswith("internal-host") for x in out), out
    assert "identifier findings: 2" in r.stdout


def test_commit_message_account_number(repo):
    (repo / "x.txt").write_text("x\n")
    _commit(repo, "deploy to %s" % ACCT)
    r = _run(repo, "--no-tree", "--commits", "HEAD~1..HEAD")
    assert r.returncode == 1 and "COMMIT_MSG:1:11: account-id" in r.stdout


def test_commit_range_rejects_an_option(repo):
    assert _run(repo, "--commits", "--all").returncode == 2


def test_bad_allowlist_line(repo):
    (repo / "tools" / "check_identifiers.allow").write_text("* | only-two\n")
    r = _run(repo)
    assert r.returncode != 0 and "PATH_GLOB | PATTERN | REASON" in r.stderr + r.stdout


def test_repository_is_clean():
    """The repository itself passes (the CI scan job runs the same check)."""
    if shutil.which("git") is None or not (ROOT / ".git").exists():
        pytest.skip("not a git checkout")
    r = subprocess.run([sys.executable, str(SCRIPT)], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout[-3000:]
