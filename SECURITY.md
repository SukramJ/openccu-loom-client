# Security policy

## Supported versions

Only the latest release of `openccu-loom-client` receives fixes. The integration
[Homematic(IP) Local for OpenCCU](https://github.com/SukramJ/homematicip_local)
pins a version and takes a fix over with a release of its own.

## Reporting a security problem

Report it privately through GitHub:
<https://github.com/SukramJ/openccu-loom-client/security/advisories/new>.
Do not open a public issue. Include the version
(`openccu_loom_client.const.VERSION`) and the steps or the data that reproduce
it. Remove tokens, passwords, addresses and names of your own system first.

## Scope

In scope is what one of these can do to a program that uses this library, or to
the devices and credentials it holds:

- a device on the network that announces itself as an openccu-loom daemon;
- a daemon or an openccu-lite box that is compromised or imitated, through its
  answers and events;
- someone on the path of a connection that uses TLS;
- a name, an address or a value from outside that changes a request, a path or
  a log.

The workflows and requirements that generate, build and publish the package are
in scope too, and so is a release that does not match the tag it names.

Out of scope: the daemon itself, which has its own repository, and who may call
the functions of this package; the program that uses it decides that. Plain HTTP
can be read and changed on its path.
