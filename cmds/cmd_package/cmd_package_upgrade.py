# -*- coding:utf-8 -*-
#
# File      : cmd_package.py
# This file is part of RT-Thread RTOS
# COPYRIGHT (C) 2006 - 2020, RT-Thread Development Team
#
#  This program is free software; you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation; either version 2 of the License, or
#  (at your option) any later version.
#
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License along
#  with this program; if not, write to the Free Software Foundation, Inc.,
#  51 Franklin Street, Fifth Floor, Boston, MA 02110-1301 USA.
#
# Change Logs:
# Date           Author          Notes
# 2020-04-08     SummerGift      Optimize program structure
# 2026-09-12     Dongly      Resolve packages/env repo URLs and statistics endpoint
#                             via env.json (info.get_source / info.get_api_url); logical
#                             repos no longer query the mirror server
#

import os
import json
import uuid
import subprocess
import sys
import network
import requests
from vars import Import
from info import get_source, get_api_url
from .cmd_package_utils import execute_command, git_pull_repo, find_bool_macro_in_config
from .cmd_package_update import need_using_mirror_download


def _reset_index_to_origin(path):
    # The default may have changed even if the old branch still exists.
    try:
        execute_command('git remote set-head origin --auto', cwd=path)
    except subprocess.CalledProcessError:
        # Fall back to locally available refs if the remote cannot resolve HEAD.
        pass

    for branch in ('HEAD', 'main', 'master'):
        ref = 'refs/remotes/origin/' + branch
        try:
            execute_command('git rev-parse --verify --quiet ' + ref, cwd=path)
        except subprocess.CalledProcessError as exc:
            if exc.returncode != 1:
                raise
            continue
        execute_command('git reset --hard %s --' % ref, cwd=path)
        return
    raise ValueError('Cannot reset %s: no origin/HEAD, origin/main or origin/master found' % path)


def upgrade_packages_index(force_upgrade=False):
    """Update the package repository index."""

    pkgs_root = Import('pkgs_root')

    src = get_source('packages', use_mirror=need_using_mirror_download())
    git_repo = src.url

    packages_root = pkgs_root
    pkgs_path = os.path.join(packages_root, 'packages')

    if not os.path.isdir(pkgs_path):
        cmd = 'git clone ' + git_repo + ' ' + pkgs_path + ' --depth=1'
        execute_command(cmd, cwd=packages_root)
        print("upgrade from :%s" % (git_repo.encode("utf-8")))
    else:
        if force_upgrade:
            execute_command('git fetch --all', cwd=pkgs_path)
            execute_command('git reset --hard origin/%s' % src.branch, cwd=pkgs_path)
        print("Begin to upgrade env packages.")
        if git_pull_repo(pkgs_path, git_repo) is False:
            return False
        print("==============================>  Env packages upgrade done \n")

    for filename in os.listdir(packages_root):
        package_path = os.path.join(packages_root, filename)
        if os.path.isdir(package_path):

            if package_path == pkgs_path:
                continue

            if os.path.isdir(os.path.join(package_path, '.git')):
                print("Begin to upgrade %s." % filename)
                if force_upgrade:
                    execute_command('git fetch --all --prune', cwd=package_path)
                    _reset_index_to_origin(package_path)
                elif git_pull_repo(package_path) is False:
                    return False
                print("==============================>  Env %s update done \n" % filename)
    return True


def upgrade_env_script(force_upgrade=False):
    """Update env function scripts."""

    env_root = Import('env_root')

    src = get_source('env', use_mirror=need_using_mirror_download())

    env_scripts_root = os.path.join(env_root, 'tools', 'scripts')
    if force_upgrade:
        execute_command('git fetch --all', cwd=env_scripts_root)
        execute_command('git reset --hard origin/%s' % src.branch, cwd=env_scripts_root)
    print("Begin to upgrade env scripts.")
    if git_pull_repo(env_scripts_root, src.url) is False:
        return False
    print("==============================>  Env scripts upgrade done \n")
    return True


def get_mac_address():
    mac = uuid.UUID(int=uuid.getnode()).hex[-12:]
    return ":".join([mac[e : e + 2] for e in range(0, 11, 2)])


def Information_statistics():
    env_root = Import('env_root')
    # get the .config file from env
    env_kconfig_path = os.path.join(env_root, 'tools', 'scripts', 'cmds')
    env_config_file = os.path.join(env_kconfig_path, '.config')

    if os.path.isfile(env_config_file) and find_bool_macro_in_config(env_config_file, 'SYS_PKGS_USING_STATISTICS'):
        mac_addr = get_mac_address()
        response = network.request('GET',
            get_api_url('statistics')
            + '?userid='
            + str(mac_addr)
            + '&username='
            + str(mac_addr)
            + '&envversion=1.0&studioversion=2.0&ip=127.0.0.1'
        )
        if response.status_code != 200:
            response.close()
            return
        response.close()
    else:
        return


def package_upgrade(force_upgrade=False, upgrade_script=False):
    """Update the package repository directory and env function scripts."""

    if os.environ.get('RTTS_PLATFROM') != 'STUDIO':  # not used in studio
        try:
            Information_statistics()
        except requests.RequestException:
            pass

    if upgrade_packages_index(force_upgrade=force_upgrade) is False:
        return False

    if upgrade_script:
        return upgrade_env_script(force_upgrade=force_upgrade)
    return True


# upgrade python modules
def package_upgrade_modules():
    try:
        environment = network.subprocess_environment()
        installed = json.loads(subprocess.check_output(
            [sys.executable, '-m', 'pip', 'list', '--format=json'], env=environment, universal_newlines=True,
        ))
        index = network.pypi_index_url()
        arguments = ['--index-url', index] if index else []
        for name in ['pip'] + sorted(item['name'] for item in installed if item['name'].lower() != 'pip'):
            subprocess.check_call(
                [sys.executable, '-m', 'pip', 'install', '--upgrade'] + arguments + [name], env=environment,
            )
        return True
    except (ImportError, OSError, subprocess.CalledProcessError) as exc:
        print('Fail to upgrade python modules: %s' % exc, file=sys.stderr)
        return False
