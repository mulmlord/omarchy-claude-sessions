# Sourced by sessions.sh, usage.sh and focus.sh. Sets config_dirs: the main
# Claude Code config folder first, then any further ones (a second account run
# with CLAUDE_CONFIG_DIR), one per line in ~/.config/mulm.claude-sessions/config-dirs.
# engine.py reads the same list.
config_list=${XDG_CONFIG_HOME:-$HOME/.config}/mulm.claude-sessions/config-dirs
config_dirs=("${CLAUDE_CONFIG_DIR:-$HOME/.claude}")
if [[ -r $config_list ]]; then
  while IFS= read -r d || [[ -n $d ]]; do
    d=${d/#\~/$HOME}; d=${d%/}
    [[ $d == /* && -d $d && " ${config_dirs[*]} " != *" $d "* ]] && config_dirs+=("$d")
  done < "$config_list"
fi
