# Security

## Reporting a vulnerability

Report privately. Do not open a public issue for a security problem.

- Use GitHub's **Report a vulnerability** (the Security tab of this repository), or
- email the address on the maintainer's GitHub profile (github.com/AbuCTF).

Include `hutch --version`, your OS, and the smallest script that shows the problem. Leave out
anything that identifies a site or account you were testing. Expect an acknowledgement within a
few days; please hold public disclosure until a fix is out.

## Supported versions

Fixes land on `master` and in the next release. Report against the latest version; older ones are
not patched in place.

## Responsible use

Hutch drives a real, consenting browser on your own machine for automation, testing and agents.
It is for work you are authorized to do: your own sites and accounts, systems you have permission
to test, and tasks a person could do by hand in the same browser. It is not a tool for defeating
another party's access controls, rate limits or anti-abuse systems without permission, for
impersonation, or for anything you could not do yourself in that browser. Hutch adds no stealth
scripts and fakes nothing — it is the real browser — and that honesty is the point: use it where
the real browser is welcome.
