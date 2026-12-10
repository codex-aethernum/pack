#!/usr/bin/env bash
# Use host libraries for the game rather than the AppImage's launcher libraries.
unset LD_LIBRARY_PATH LD_PRELOAD QT_PLUGIN_PATH QT_QPA_PLATFORM_PLUGIN_PATH
exec "$@"
