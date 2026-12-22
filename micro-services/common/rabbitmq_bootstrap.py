"""Provision a non-admin broker identity per message producer/consumer."""
import os
import httpx

def main():
    base = "http://rabbitmq:15672/api"
    admin = (os.environ["RABBITMQ_ADMIN_USER"], os.environ["RABBITMQ_ADMIN_PASSWORD"])
    with httpx.Client(auth=admin, timeout=15, trust_env=False) as client:
        for direction in ("requests", "responses"):
            name = "dspace.retrieval." + direction
            for path, payload in (
                (f"/exchanges/%2F/{name}", {"type":"direct","durable":True,"auto_delete":False,"internal":False,"arguments":{}}),
                (f"/queues/%2F/{name}", {"durable":True,"auto_delete":False,"arguments":{}}),
            ):
                client.put(base + path, json=payload).raise_for_status()
            client.post(base + f"/bindings/%2F/e/{name}/q/{name}", json={"routing_key":name,"arguments":{}}).raise_for_status()
        for service, queue_write, queue_read in (
            ("ms1", "responses", "requests"), ("ms4", "requests", "responses")
        ):
            user = "agente_" + service
            key = os.environ["RABBITMQ_" + service.upper() + "_PASSWORD"]
            if len(key) < 24 or key == admin[1]:
                raise RuntimeError("Broker credentials must be strong and distinct")
            res = client.put(f"{base}/users/{user}", json={"password": key, "tags": ""})
            res.raise_for_status()
            prefix = r"dspace\.retrieval\."
            res = client.put(f"{base}/permissions/%2F/{user}", json={
                "configure": "(?!)",
                "write": "^" + prefix + queue_write + "$",
                "read": "^" + prefix + queue_read + "$"
            })
            res.raise_for_status()
        # no anonymous/default guest access
        if admin[0] != "guest":
            res = client.delete(f"{base}/users/guest")
            if res.status_code not in (204, 404):
                res.raise_for_status()
if __name__ == "__main__":
    main()
