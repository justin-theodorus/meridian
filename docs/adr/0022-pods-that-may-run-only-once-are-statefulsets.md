# Pods that may run only once are StatefulSets, and a Service leads the gateway to the Simulator

On Kubernetes (`deploy/kind/`) two rules of the design meet mechanisms that Compose does not have: a controller that replaces pods, and Services between them.

**One gateway per database, one Simulator per Tape.** Both are StatefulSets with one replica. A Deployment with the strategy `Recreate` is not enough: it waits for the old pod only when the Deployment is updated. When a pod is deleted, its ReplicaSet starts the next one while the old one still stops. A StatefulSet creates the next pod only once the old one is gone.

A forced deletion (`kubectl delete pod --force`) breaks that too, because it frees the pod's name without waiting for its processes. So the chaos harness does not kill pods that way. It sends SIGKILL to the pod's processes on the node, which is what a crash looks like, and then deletes the pod normally.

**Nothing may hold a request back and send it again on a new connection** (ADR 0011, 0021). The gateway reaches the Simulator through a ClusterIP Service, and that is safe:

- kube-proxy is no proxy for the traffic. In the mode `iptables`, which `cluster.yaml` fixes, it only writes NAT rules into the kernel. The TCP connection runs from the gateway's socket to the Simulator's, so nobody in between accepts a connection, keeps a request or opens a connection of its own.
- The pod is chosen once per connection. When it dies, its connections end or time out, and are never moved to the next pod.

We tried it on Kubernetes 1.37 with a server frozen behind a Service, clients in front of it, and both sides killed:

| Connection | What became of it |
| --- | --- |
| made, request sent, client killed, then server killed | the next pod got nothing of it |
| made, request sent, client alive, server killed | the client got a connection reset, the next pod got nothing |
| not made yet, because the server's queue was full | went on to the dead pod's address and timed out, although the next pod was already serving others |

The last row also stops the fills for as long as the gateway's request for updates waits for its connection. That request therefore gives up on connecting after 2 seconds and tries again, while it still waits 30 seconds for an answer on a connection that is made. Giving up is safe, because nothing was sent yet.

The Simulator's Service publishes its pod also while it is not ready. Otherwise a gateway would be refused while the Simulator hangs, and requests would not queue in front of it as they do without Kubernetes. It is also what lets `freeze-simulator` test the fence of ADR 0011.

So no service mesh, ingress or other proxy that ends connections may be put between the gateway and the Simulator. Such proxies accept a request before they have a connection to the pod, and many repeat it by themselves. Other modes of kube-proxy also work in the kernel, but we have not tried them.

## Considered Options

- A headless Service, which gives the gateway the pod's own address: no NAT at all, but the address changes with every pod, and the experiment showed nothing to gain.
- A database lock that keeps a second gateway from starting: would protect every deployment, not only this one, but it is a change to the gateway that no deployment we have needs.
