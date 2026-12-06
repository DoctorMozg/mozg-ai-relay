# Contributing to Mozg AI Relay

Read the [Contributor License Agreement](CLA.md) before opening a pull request. The CLA lets Relay accept contributions under both the AGPL and its [commercial license](LICENSE-COMMERCIAL.md). You keep the copyright in your contributions.

The CLA check posts signing instructions on your first pull request. Sign once by posting this exact comment on the pull request.

```text
I have read the CLA Document and I hereby sign the CLA
```

The check reuses your signature for later pull requests. If it needs to check again, comment `recheck` on the pull request. To sign on behalf of a legal entity or arrange signing outside GitHub, contact <mailbox@sgon.ai> before submitting your contribution.

The [development checks](README.md#development) are listed in the project README.

## Maintaining the CLA workflow

The repository's Actions event policy allows `pull_request_target` and `issue_comment` for `.github/workflows/cla.yml`. GitHub blocks `pull_request_target` by default on public repositories, so recreate this policy if you move the project to a new public repository. [GitHub's Actions event policy documentation](https://docs.github.com/en/actions/reference/security/securely-using-pull_request_target#default-policy-for-pull_request_target)

The workflow uses the built-in GitHub token to post signing instructions and store signatures on the `cla-signatures` branch.
