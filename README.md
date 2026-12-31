# BleachBit

**Free up disk space and protect your privacy.**

BleachBit is a free, open source CCleaner alternative for Windows and Linux.
Choose what to clean, preview the files, and see how much space you could
recover before you delete anything.

**[Download for Windows](https://www.bleachbit.org/download/windows)** ·
**[Download for Linux](https://www.bleachbit.org/download/linux)** ·
[Other downloads](https://www.bleachbit.org/download)

Maintained since 2008. No ads, subscriptions, or telemetry.

![BleachBit on Windows showing selected cleaners, individual files, and estimated disk space savings after a preview](https://www.bleachbit.org/images/bleachbit_5_1_1_main_window_windows_11.png)

## What can I clean?

* Clear browser caches in Firefox, Chrome, and Edge without clearing saved passwords.
* Remove browsing history and cookies. Use the [cookie manager](https://docs.bleachbit.org/doc/cookie-manager/) to keep cookies for sites you choose.
* Delete temporary files, application logs, and lists of recently opened files.
* [Shred files and wipe free space](https://docs.bleachbit.org/doc/shred-files-and-wipe-disks/) to make deleted data harder to recover.

## Try a preview

1. Expand **Firefox** and select **Cache**. Make sure all other options are unchecked.
2. Click **Preview** to see the files and estimated space savings. This step leaves your files untouched.
3. If you want to clear the cache, close Firefox and click **Clean**.

You can run the same preview from a Linux terminal with BleachBit installed.

```sh
bleachbit --preview firefox.cache
```

The file list ends with a summary like this.

```text
Disk space to be recovered: 6.3MB
Files to be deleted: 36
```

See the [command line guide](https://docs.bleachbit.org/doc/command-line-interface/)
for Windows examples, more cleaning options, and scheduling.

## Running from source

To run BleachBit without installation, first install the system dependencies,
then build the translations and run it:

```sh
make install-deps       # runtime deps (auto-detects Debian/Fedora/openSUSE/Arch)
make -C po local        # build translations
python3 bleachbit.py
```

If your Linux distribution already has the dependencies, you can skip
`make install-deps`. To try the preview above from the source directory, run
`python3 bleachbit.py --preview firefox.cache`. For more options, run
`python3 bleachbit.py --help`.

Read more about [running from source](https://docs.bleachbit.org/dev/running-from-source-code/).

## Help and support

If BleachBit helps you, [star the project on GitHub](https://github.com/bleachbit/bleachbit)
to help others discover it.

* [BleachBit home page](https://www.bleachbit.org)
* [Support](https://www.bleachbit.org/help)
* [Documentation](https://docs.bleachbit.org)

## Localization

Read [translation documentation](https://www.bleachbit.org/contribute/translate) or translate now in [Weblate](https://hosted.weblate.org/projects/bleachbit/), a web-based translation platform.

<a href="https://hosted.weblate.org/engage/bleachbit/">
      <img src="https://hosted.weblate.org/widgets/bleachbit/-/multi-auto.svg" alt="Translation status"/>
</a>

## Licenses

BleachBit itself, including source code and cleaner definitions, is licensed under the [GNU General Public License version 3](COPYING), or at your option, any later version.

markovify is licensed under the [MIT License](https://github.com/jsvine/markovify/blob/master/LICENSE.txt).

## Development

To develop, run the test suite, or build packages, install the
extra build/test/lint/packaging tools too:

```sh
make install-deps-dev
```

Common commands include:

```sh
make tests   # run tests
make lint    # check .py and .sh files for issues
make pretty  # format .py and .xml files
```

More resources:

* [![Tests](https://img.shields.io/github/actions/workflow/status/bleachbit/bleachbit/tests.yml?branch=master&label=Tests)](https://github.com/bleachbit/bleachbit/actions/workflows/tests.yml)
* [![Windows build](https://img.shields.io/github/actions/workflow/status/bleachbit/bleachbit/windows_build.yaml?branch=master&label=Windows%20build)](https://github.com/bleachbit/bleachbit/actions/workflows/windows_build.yaml)
* [![Coverage](https://img.shields.io/coverallsCoverage/github/bleachbit/bleachbit?branch=master)](https://coveralls.io/github/bleachbit/bleachbit?branch=master)
* [CleanerML Repository](https://github.com/bleachbit/cleanerml)
* [BleachBit Miscellaneous Repository](https://github.com/bleachbit/bleachbit-misc)
* [Winapp2.ini Repository](https://github.com/bleachbit/winapp2.ini)

### Docker-based Linux builds

The `docker/build.sh` script sets up a container, runs `make tests`,
and builds packages for a selected distribution. Usage:

```sh
./docker/build.sh <distro> # distro is one of {debian, fedora, opensuse}
```

Artifacts are copied to `./docker-artifacts/<distro>` on the host.

### AppImage

Run `make appimage` to build a release AppImage in Docker on Ubuntu 24.04.
This runs `./docker/build.sh appimage` and requires Docker. The build writes
the new file to `docker-artifacts/appimage/` after checking that bundled
shared libraries require at most glibc 2.39 and that `--sysinfo` and
`--gui --exit` pass with temporary preferences.

For local development, `make appimage-native` uses the host libraries and
writes the AppImage to the source directory. A build on a newer host may
require a newer glibc than the release supports.
