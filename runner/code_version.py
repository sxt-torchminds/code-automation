"""
Which code is in this image. The image build (runner/Dockerfile) runs this file and keeps its answer in /runner/CODE_VERSION:

    65c3f31eecac                                      exactly this Git commit
    65c3f31eecac + uncommitted changes 3fa21b9c       this commit with changes; the same files always give the same second number
    (empty)                                           the build had no Git repository to ask

app.py puts FRAMEWORK_VERSION in front ("v1.0.0 (65c3f31eecac)") and sends it with every result as runner_version. FRAMEWORK_VERSION
alone does not say which code ran: it is the name of the images, and stays the same ("dev") from one change to the next.
"""
import os
import subprocess
import sys
import tempfile

PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "CODE_VERSION")
# The files of the repository that go into the image, as folders, and what of them does not. A test compares this with the Dockerfile.
IN_IMAGE = ("contract", "runner", "adapters", "playbooks", "templates/memory")
NOT_IN_IMAGE = (":(exclude)runner/tests", ":(exclude)runner/README.md", ":(exclude)contract/README.md")
UNKNOWN = "commit not known"


def describe(git_dir, root):
    """The files in root compared with the last commit of this repository, or "". Neither of them is changed."""
    with tempfile.TemporaryDirectory() as tmp:
        # its own index and its own place for new objects, so the repository is only read
        env = {**os.environ, "GIT_DIR": git_dir, "GIT_WORK_TREE": root, "GIT_INDEX_FILE": os.path.join(tmp, "index"),
               "GIT_OBJECT_DIRECTORY": os.path.join(tmp, "objects"), "GIT_ALTERNATE_OBJECT_DIRECTORIES": os.path.join(git_dir, "objects")}
        os.mkdir(env["GIT_OBJECT_DIRECTORY"])

        def git(*args):
            return subprocess.run(["git", "-c", "safe.directory=*", "-c", "core.fsmonitor=false", *args], cwd=root, env=env, check=True,
                                  capture_output=True, text=True).stdout.strip()
        try:
            commit = git("rev-parse", "--verify", "HEAD^{commit}")
            git("read-tree", commit)
            git("add", "-A", "--", *IN_IMAGE, *NOT_IN_IMAGE)
            files = git("write-tree")
            return commit[:12] + ("" if files == git("rev-parse", commit + "^{tree}") else f" + uncommitted changes {files[:8]}")
        except (OSError, subprocess.CalledProcessError) as e:
            print("code_version:", str(getattr(e, "stderr", "") or e).strip()[:300], file=sys.stderr)
            return ""


def full(name, path=PATH):
    """The version with its name: "dev (65c3f31eecac)"."""
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read().strip()
    except OSError:
        text = ""
    return f"{name} ({text or UNKNOWN})"


if __name__ == "__main__":
    print(describe(*sys.argv[1:3]))
