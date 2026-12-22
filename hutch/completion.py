"""Tab completion: commands first, then profile names where a command takes one."""

_BASH = """_hutch() {{
  local word=${{COMP_WORDS[COMP_CWORD]}}
  if [ "$COMP_CWORD" -eq 1 ]; then
    COMPREPLY=($(compgen -W "{commands}" -- "$word"))
  elif [ "$COMP_CWORD" -eq 2 ] && [[ " {profiles} " == *" ${{COMP_WORDS[1]}} "* ]]; then
    COMPREPLY=($(compgen -W "$(hutch _names 2>/dev/null)" -- "$word"))
  elif [ "$COMP_CWORD" -eq 2 ] && [[ " help connect disconnect " == *" ${{COMP_WORDS[1]}} "* ]]; then
    if [ "${{COMP_WORDS[1]}}" = help ]; then COMPREPLY=($(compgen -W "all {commands}" -- "$word"))
    else COMPREPLY=($(compgen -W "{agents}" -- "$word")); fi
  fi
}}
complete -o default -F _hutch hutch
"""

_ZSH = """#compdef hutch
_hutch() {{
  local -a commands
  commands=({described})
  if (( CURRENT == 2 )); then
    _describe command commands
  elif (( CURRENT == 3 )) && [[ " {profiles} " == *" $words[2] "* ]]; then
    compadd -- ${{(f)"$(hutch _names 2>/dev/null)"}}
  elif (( CURRENT == 3 )) && [[ $words[2] == help ]]; then
    compadd -- all {commands}
  elif [[ $words[2] == (connect|disconnect) ]]; then
    compadd -- {agents}
  else
    _files
  fi
}}
if [ "$funcstack[1]" = "_hutch" ]; then _hutch "$@"; else compdef _hutch hutch; fi
"""

_FISH = """complete -c hutch -n __fish_use_subcommand -f
{described}
complete -c hutch -n '__fish_seen_subcommand_from {profiles}' -f -a '(hutch _names 2>/dev/null)'
complete -c hutch -n '__fish_seen_subcommand_from connect disconnect' -f -a '{agents}'
complete -c hutch -n '__fish_seen_subcommand_from help' -f -a 'all {commands}'
"""

_POWERSHELL = """Register-ArgumentCompleter -Native -CommandName hutch -ScriptBlock {{
  param($word, $ast, $position)
  $words = @($ast.CommandElements | ForEach-Object {{ $_.ToString() }})
  $at = $words.Count - [int]($word -ne '')
  $choices = if ($at -le 1) {{ '{commands}' -split ' ' }}
    elseif ($at -eq 2 -and ' {profiles} '.Contains(" $($words[1]) ")) {{ hutch _names 2>$null }}
    elseif ($words[1] -in 'connect', 'disconnect') {{ '{agents}' -split ' ' }}
    elseif ($at -eq 2 -and $words[1] -eq 'help') {{ 'all {commands}' -split ' ' }}
  $choices | Where-Object {{ $_ -like "$word*" }} | ForEach-Object {{ [System.Management.Automation.CompletionResult]::new($_) }}
}}
"""

INSTALL = {
    "bash": "hutch completion bash > ~/.local/share/bash-completion/completions/hutch",
    "zsh": "add to ~/.zshrc, after compinit: source <(hutch completion zsh)",
    "fish": "hutch completion fish > ~/.config/fish/completions/hutch.fish",
    "powershell": "add to $PROFILE: hutch completion powershell | Out-String | Invoke-Expression",
}


def script(shell, commands, profiles, agents):
    """`commands` maps each name to its summary, `profiles` are the ones whose first word is a profile name."""
    words = {"commands": " ".join(commands), "profiles": " ".join(profiles), "agents": " ".join(agents)}
    if shell == "bash":
        return _BASH.format(**words)
    if shell == "zsh":
        return _ZSH.format(described=" ".join(f"'{n}:{_plain(s)}'" for n, s in commands.items()), **words)
    if shell == "fish":
        return _FISH.format(described="\n".join(f"complete -c hutch -n __fish_use_subcommand -a {n} -d '{_plain(s)}'"
                                                for n, s in commands.items()), **words)
    return _POWERSHELL.format(**words)


def _plain(summary):
    return summary.replace("'", "").replace(":", "")
