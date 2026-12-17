#!/usr/bin/env python3

import argparse
import functools
import glob
import operator
import os
import re
import shutil
import subprocess
import tempfile
import time


def system(cmd: str) -> None:
    subprocess.run(cmd, shell=True, check=True)


def output(*cmd: str, stdin=None) -> str:
    return subprocess.run(
        cmd, stdin=stdin, check=True, capture_output=True, text=True
    ).stdout


def ark_subjects(tag: str) -> set:
    """
    The subjects of the commits that a kernel-ark tag carries on top of the
    stable release it is based on, e.g. v7.3.9..kernel-7.3.9-0.

    Fedora backports upstream fixes that we carry as well (e.g. the IPU6
    camera fixes for the Surface Pro 8 and 9), and applying them a second
    time either fails or, worse, duplicates table entries.
    """
    base = "v%s" % tag.split("-")[1]

    try:
        log = output("git", "log", "--no-merges", "--format=%s", "%s..%s" % (base, tag))
    except subprocess.CalledProcessError:
        print("Could not list the commits in %s..%s, applying all patches" % (base, tag))
        return set()

    return set(log.splitlines())


def apply_patches(patch: str, skip: set) -> None:
    """
    Apply an mbox one commit at a time, leaving out the commits whose subject
    is in skip, i.e. the ones kernel-ark already has.
    """
    with tempfile.TemporaryDirectory() as tmp:
        count = int(output("git", "mailsplit", "-o%s" % tmp, patch))

        for i in range(1, count + 1):
            mail = os.path.join(tmp, "%04d" % i)

            with open(mail, "rb") as f:
                info = output(
                    "git",
                    "mailinfo",
                    os.path.join(tmp, "msg"),
                    os.path.join(tmp, "patch"),
                    stdin=f,
                )

            subject = ""
            for line in info.splitlines():
                if line.startswith("Subject: "):
                    subject = line[len("Subject: "):]

            if subject in skip:
                print("Skipping '%s': already in %s" % (subject, args.package_tag))
                continue

            system("git am -3 '%s'" % mail)


def release_patches() -> list:
    """
    Fedora applies the patches in redhat/patches only when it builds the
    kernel for some releases (see redhat/fedora-stable-release.sh), to keep
    defaults that the userspace of older releases relies on (e.g. AF_ALG
    stays unrestricted on Fedora 44 and older). Do the same for the release
    we are building on.
    """
    script = "redhat/fedora-stable-release.sh"

    try:
        release = int(output("rpm", "--eval", "%{?fedora}").strip())
    except (OSError, subprocess.CalledProcessError, ValueError):
        return []

    if not os.path.exists(script):
        return []

    with open(script) as f:
        match = re.search(r"^\s*%d\)(.*?);;" % release, f.read(), re.M | re.S)

    if not match or "ApplyPatches=1" not in match.group(1):
        return []

    return sorted(glob.glob(os.path.realpath("redhat/patches/*.patch")))


parser = argparse.ArgumentParser(usage="Build a patched Fedora kernel")

parser.add_argument(
    "--package-name",
    help="The name of the patched package (e.g. foo -> kernel-foo).",
    required=True,
)

parser.add_argument(
    "--package-tag",
    help="The upstream tag to build.",
    required=True,
)

parser.add_argument(
    "--package-release",
    help="The release suffix of the modified package.",
    required=True,
)

parser.add_argument(
    "--ark-dir",
    help="The local path to the kernel-ark repository.",
    default="kernel-ark",
)

parser.add_argument(
    "--ark-url",
    help="The remote path to the kernel-ark repository.",
    default="https://gitlab.com/cki-project/kernel-ark",
)

parser.add_argument(
    "--patch",
    help="Applies a patch to the kernel source.",
    action="append",
    nargs="+",
)

parser.add_argument(
    "--config",
    help="Applies a KConfig fragment to the kernel source.",
    action="append",
    nargs="+",
)

parser.add_argument(
    "--file",
    help="Copy a file into the RPM buildroot.",
    action="append",
    nargs="+",
)

parser.add_argument(
    "--buildopts",
    help="Enable or disable options of the kernel spec file.",
    action="append",
    nargs="+",
)

parser.add_argument(
    "--mode",
    help="Whether to build a source RPM or binary RPMs.",
    choices=["rpms", "srpm"],
    default="rpms",
)

parser.add_argument(
    "--outdir",
    help="The directory where the built RPM files will be saved.",
    default="out",
)

args = parser.parse_args()

patches = [] if not args.patch else functools.reduce(operator.add, args.patch)
configs = [] if not args.config else functools.reduce(operator.add, args.config)
files = [] if not args.file else functools.reduce(operator.add, args.file)
buildopts = [] if not args.buildopts else functools.reduce(operator.add, args.buildopts)

# Make paths absolute.
patches = [os.path.realpath(x) for x in patches]
configs = [os.path.realpath(x) for x in configs]
files = [os.path.realpath(x) for x in files]
outdir = os.path.realpath(args.outdir)

# Clone the kernel-ark repository if it doesn't exist.
if not os.path.exists(args.ark_dir):
    system("git clone '%s' '%s'" % (args.ark_url, args.ark_dir))

os.chdir(args.ark_dir)

# Check out the requested tag.
system("git fetch --tags")
system("git clean -dfx")
system("git checkout -b 'build/%s'" % time.time())
system("git reset --hard '%s'" % args.package_tag)

# Apply the release specific patches of kernel-ark, like Fedora does
for patch in release_patches():
    system("git am -3 '%s'" % patch)

# Apply patches, except the commits kernel-ark already carries
skip = ark_subjects(args.package_tag)

for patch in patches:
    apply_patches(patch, skip)

# Copy files
for file in files:
    shutil.copy(file, "redhat/fedora_files/")

# Apply config options
#
# The format that the kernel-ark tree expects is a bit different from
# a standard kernel config. Every option is split into a single file
# named after that config.
#
# Example:
#   $ cat redhat/configs/common/generic/CONFIG_PCI
#   CONFIG_PCI=y
#
# This supposedly makes things easier for Red Hat developers,
# but it also ends up being really annoying for us.
for config in configs:
    with open(config) as f:
        lines = f.readlines()

    # Filter out comments, this means only selecting lines that look like:
    #   - CONFIG_FOO=b
    #   - # CONFIG_FOO is not set
    for line in lines:
        enable = line.startswith("CONFIG_")
        disable = line.startswith("# CONFIG_")

        if not enable and not disable:
            continue

        NAME = ""

        if enable:
            NAME = line.split("=")[0]
        elif disable:
            NAME = line[2:].split(" ")[0]

        print("Applying %s" % line.rstrip("\n"))

        with open("redhat/configs/custom-overrides/generic/%s" % NAME, "w") as f:
            f.write(line)

system("git add redhat/configs/custom-overrides/generic")
system("git commit --allow-empty -m 'Merge %s config'" % args.package_name)

cmd = ["make"]

if args.mode == "rpms":
    cmd.append("dist-rpms")
else:
    cmd.append("dist-srpm")

cmd.append("SPECPACKAGE_NAME='kernel-%s'" % args.package_name)
cmd.append("DISTLOCALVERSION='.%s'" % args.package_name)
cmd.append("BUILD='%s'" % args.package_release)

if len(buildopts) > 0:
    cmd.append("BUILDOPTS='%s'" % " ".join(buildopts))

# Build RPMS
system(" ".join(cmd))

if args.mode == "rpms":
    rpmdir = "RPMS"
else:
    rpmdir = "SRPMS"

# Copy built RPMS to output directory
os.makedirs(outdir, exist_ok=True)
system("cp -r redhat/rpm/%s/* '%s'" % (rpmdir, outdir))
