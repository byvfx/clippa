# Sourced by deploy/{hub,record,claude,agent,kitsu}/deploy.sh: pack_dir <dir> [tar option ...]
# writes <dir>'s contents as a gzipped tar to stdout, for `| ssh nas "tar -C ... -xzf -"`.
#
# macOS's tar is bsdtar. It stores each file's extended attributes as LIBARCHIVE.xattr pax
# headers (every file a Mac has downloaded carries com.apple.provenance), and GNU tar on the
# NAS prints "Ignoring unknown extended header keyword" for each one: hundreds of lines that
# bury the build's output (#498). So bsdtar leaves out extended attributes, and on macOS also Mac
# metadata and AppleDouble ._ files (COPYFILE_DISABLE, --no-mac-metadata, which other builds of
# bsdtar such as Windows' own tar.exe may not take). GNU tar (Linux, Git Bash) is unchanged.
# No bash-4 syntax: macOS runs these with bash 3.2.

pack_dir() {
    local dir=$1
    shift
    # A variable, not `tar --version | grep -q`: under pipefail grep stopping early can SIGPIPE tar.
    case "$(tar --version 2>/dev/null)" in
        *bsdtar*)
            if [ "$(uname)" = Darwin ]; then
                COPYFILE_DISABLE=1 tar --no-xattrs --no-mac-metadata -C "$dir" "$@" -czf - .
            else
                tar --no-xattrs -C "$dir" "$@" -czf - .
            fi ;;
        *) tar -C "$dir" "$@" -czf - . ;;
    esac
}
