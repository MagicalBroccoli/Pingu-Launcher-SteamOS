# Pingu Launcher SteamOS modules

Builds the `pingu_policy` kernel module of [Pingu Launcher](https://github.com/MagicalBroccoli/Pingu-Launcher)
for Valve's SteamOS kernels. The launcher downloads the module for the running kernel from this
repository's releases.

The [workflow](.github/workflows/build.yml) runs every six hours. It records the kernels that Valve's
channels list in `kernels.json`, then builds every recorded kernel that has no module from the sources
of the launcher's latest release, tests it in a VM and publishes it, signed, in the release
`interface-<N>`. Delete an entry of `kernels.json` to stop building a kernel.

## Setup

The repository needs the secret `MODULE_SIGNING_KEY`, the Ed25519 private key whose public half is in
`launcher/src/steamos.rs` of the launcher:

```sh
gh secret set MODULE_SIGNING_KEY < module-signing.pem
```

## Local build

With a launcher checkout after `make bootstrap pingu-policy/validation/manifest.json`:

```sh
python3 modules.py plan --source ../Pingu-Launcher
KERNEL='<one entry of the plan>' python3 modules.py build --source ../Pingu-Launcher
```
