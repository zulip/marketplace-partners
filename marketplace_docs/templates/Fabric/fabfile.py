#!/usr/bin/python
# -*- coding: utf-8 -*-

import os

from fabric.api import *

f = open("./packages.txt", "r")
APT_PACKAGES = f.read()

env.user = "root"


def clean_up():
    """
    Clean up remote machine before taking snapshot.
    """
    run("rm -rf /tmp/* /var/tmp/*")
    run("history -c")
    run("cat /dev/null > /root/.bash_history")
    run("unset HISTFILE")
    run("apt-get -o DPkg::Lock::Timeout=120 -y autoremove")
    run("apt-get -o DPkg::Lock::Timeout=120 -y autoclean")
    run(r"find /var/log -mtime -1 -type f -exec truncate -s 0 {} \;")
    run("rm -rf /var/log/*.gz /var/log/*.[0-9] /var/log/*-????????")
    run("rm -rf /var/lib/cloud/instances/*")
    run("rm -rf /var/lib/cloud/instance")
    run(": > /var/mail/$USER")

    puts("Removing keys...")
    run("rm -f /root/.ssh/authorized_keys /etc/ssh/*key*")
    run("dd if=/dev/zero of=/zerofile; sync; rm /zerofile; sync")
    run("cat /dev/null > /var/log/lastlog; cat /dev/null > /var/log/wtmp")

    # droplet-agent nedes to be removed to avoid "DigitalOcean directory detected." test failure.
    run("apt-get purge droplet-agent -y")

def install_files():
    """
    Install files onto remote machine.
    Walk through the files in the "files" directory and copy them to the build system.
    File permissions will be inherited.  If you need to change permissions on uploaded files
    you can do so in a script placed in the "scripts" directory.
    """
    print("--------------------------------------------------")
    print("Copying files in ./files to remote server")
    print("--------------------------------------------------")
    rootDir = "./files"
    for dirName, subdirList, fileList in os.walk(rootDir):
        # print('Found directory: %s' % dirName)
        cDir = dirName.replace("./files", "")
        print("Entering Directory: %s" % cDir)
        if cDir:
            run("mkdir -p %s" % cDir)
        for fname in fileList:
            cwd = os.getcwd()
            rpath = cDir + "/" + fname
            lpath = cwd + "/files" + cDir + "/" + fname
            print("Moving File: %s" % lpath)
            put(lpath, rpath, mirror_local_mode=True)


def install_pkgs():
    """
    Install apt packages listed in APT_PACKAGES
    """
    # Postfix won't install without a prompt without setting some things
    # run("debconf-set-selections <<< \"postfix postfix/main_mailer_type string 'No Configuration'\"")
    # run("debconf-set-selections <<< \"postfix postfix/mailname string localhost.local\"")

    print("--------------------------------------------------")
    print("Installing apt packages in packages.txt")
    print("--------------------------------------------------")

    # Hack: Remove the command-not-found package to avoid errors during apt-get update.
    # Its post-update hook can fail on minimal Ubuntu installations (like on DO)
    # due to missing command database files, and it's not essential in this environment.
    run("apt-get remove command-not-found -o DPkg::Lock::Timeout=120 -qqy")

    # A freshly booted droplet runs apt in the background, and only one
    # apt can update the package lists at a time.  apt-get gives up right
    # away when another one is running, so retry until it succeeds.
    run(
        """timeout 600 bash -c 'until apt-get -o DPkg::Lock::Timeout=120 -qqy update; do
        echo "apt-get update failed, retrying..."
        sleep 10
    done'"""
    )

    run(
        'DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=120 -qqy -o Dpkg::Options::="--force-confdef" -o Dpkg::Options::="--force-confold" upgrade'
    )
    run(
        'DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=120 -qqy -o Dpkg::Options::="--force-confdef" -o Dpkg::Options::="--force-confold" install {}'.format(
            APT_PACKAGES
        )
    )

    # example 3rd paty repo and install certbot
    # run("apt-get -qqy install software-properties-common")
    # run("add-apt-repository ppa:certbot/certbot -y")
    # run("apt-get -qqy update")
    # run("apt-get -qqy install python-certbot-apache")


def run_scripts():
    """
    Run all scripts in the "scripts" directory on the build system
    Scripts are run in alpha-numeric order.  We recommend naming your scripts
    with a name that starts with a two digit number 01-99 to ensure run order.
    """
    print("--------------------------------------------------")
    print("Running scripts in ./scripts")
    print("--------------------------------------------------")

    cwd = os.getcwd()
    directory = cwd + "/scripts"

    for f in os.listdir(directory):

        lfile = cwd + "/scripts/" + f
        rfile = "/tmp/" + f
        print("Processing script in %s" % lfile)
        put(lfile, rfile)
        run("chmod +x %s" % rfile)
        run(rfile)


def setup_interactive_login_script():
    run("mkdir /opt/zulip")
    put("interactive_script.sh", "/opt/zulip/interactive_script.sh")
    run("chmod +x /opt/zulip/interactive_script.sh")
    run("cp /root/.bashrc /etc/skel/.zulip_bashrc")
    run("echo '/opt/zulip/interactive_script.sh' >> /root/.bashrc")

def configure_swap():
    run("fallocate -l 2G /swapfile")
    run("chmod 600 /swapfile")
    run("mkswap /swapfile")
    run("swapon /swapfile")
    run("echo '/swapfile none swap sw 0 0' >> /etc/fstab")

def wait_for_cloud_init():
    # A fresh droplet is still running first-boot cloud-init, which runs
    # its own apt-get update; that doesn't share apt-get remove/install's
    # dpkg lock, and can delete the package lists out from under them.
    # cloud-init 23.4+ exits with 2 if it finished with recoverable errors.
    run("cloud-init status --wait", warn_only=True)

def disable_conflicting_services():
    # The default Ubuntu behavior of the apt-daily.timer systemd job
    # results in `apt update` running immediately on boot if it's been
    # more than a day since the image was generated.  This can end up
    # conflicting with the other `apt` invocations run by the Zulip
    # interactive installer.  So we disabled it here and then re-enable it
    # once interactive_script.sh completes successfully.
    #
    # For more details see https://chat.zulip.org/#narrow/stream/3-backend/topic/apt-daily
    run("systemctl disable --now apt-daily.timer apt-daily-upgrade.timer")

    # Disabling a timer has no effect on the service job it already
    # triggered on boot.  Stop those jobs as well; this also cancels
    # apt-daily-upgrade.service while it is queued behind
    # apt-daily.service.
    run("systemctl stop apt-daily.service apt-daily-upgrade.service")

@task
def build_image():
    """
    Configure the build droplet, clean up and shut down for snapshotting
    """
    wait_for_cloud_init()
    disable_conflicting_services()
    install_pkgs()
    install_files()
    run_scripts()
    setup_interactive_login_script()
    configure_swap()
    clean_up()
    run("exit")
    print("----------------------------------------------------------------")
    print(" Build Complete.  Shut down your build droplet from the control")
    print(" panel before creating your snapshot.")
    print("----------------------------------------------------------------")


@task
def build_test():
    """
    Configure the build droplet, but do not clean up or shut down
    """
    install_pkgs()
    install_files()
    run_scripts()
    setup_interactive_login_script()
    print(
        "Build complete.  This droplet is NOT ready for use.  Use build_image instead of build_test for your final build"
    )
