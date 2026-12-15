"""A stand-in for every Azure API the Azure plug-in calls (ADR-020), for tests and the E2E
stack, as an ``httpx.MockTransport`` handler. Nothing here contacts Azure.

It plays Entra ID (the token endpoint, which checks the client assertion's signature,
audience, issuer, expiry and certificate thumbprint like the real one), Resource Manager
(subscriptions, billing accounts, storage accounts, Cost Management exports and queries,
Resource Graph, Advisor, Monitor) and Blob Storage. Every permission is a set the test can
change (``roles``), so each validation check can be made to fail on its own. A call it does
not know answers 403 ``AuthorizationFailed``, as Azure would without the role.

``focus_export`` writes a synthetic Cost Management FOCUS export (manifest and Parquet or
gzipped CSV) for one subscription and month: a running VM with Advisor resize advice, a VM
stopped but not deallocated, an unattached Premium disk, an unused public IP, an old
snapshot of a deleted disk, storage and bandwidth, and a credit.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
import re
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, unquote, urlencode, urlsplit
from xml.sax.saxutils import escape

import httpx
import pyarrow as pa
import pyarrow.csv as pacsv
import pyarrow.parquet as pq
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID

DIRECTORY = "8f1c2d3e-4b5a-4c6d-8e7f-901a2b3c4d5e"
SUBSCRIPTION = "1b2c3d4e-5f60-4a7b-8c9d-0e1f2a3b4c5d"
CLIENT_ID = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
STORAGE = "costexports"
CONTAINER = "focus"
FOLDER = "cloudoptics"
EXPORT = "cloudoptics-focus"
GROUP = "rg-app"
REGION = "westeurope"
NOW = datetime(2026, 10, 23, 12, tzinfo=UTC)
# Built-in role definition IDs the sign-in assigns (Azure built-in roles reference).
ROLE_IDS = {
    "acdd72a7-3385-48ef-bd42-f606fba81ae7": "Reader",
    "72fafb9e-0641-4937-9268-a91bfd8191a3": "Cost Management Reader",
    "2a2b9908-6ea1-4ae2-8e65-a410df84e7d1": "Storage Blob Data Reader",
}


def rid(kind: str, name: str, sub: str = SUBSCRIPTION) -> str:
    return f"/subscriptions/{sub}/resourceGroups/{GROUP}/providers/{kind}/{name}"


_IDS = {
    "vm_web": ("Microsoft.Compute/virtualMachines", "vm-web"),
    "vm_stopped": ("Microsoft.Compute/virtualMachines", "vm-stopped"),
    "disk_loose": ("Microsoft.Compute/disks", "disk-loose"),
    "disk_os": ("Microsoft.Compute/disks", "disk-web-os"),
    "pip_idle": ("Microsoft.Network/publicIPAddresses", "pip-idle"),
    "snap_old": ("Microsoft.Compute/snapshots", "snap-old"),
    "storage": ("Microsoft.Storage/storageAccounts", STORAGE),
}


@dataclass(frozen=True)
class Ids:
    """The fixture's resource IDs in one subscription (``Ids(sub).vm_web``)."""

    sub: str

    def __getattr__(self, name: str) -> str:
        if name not in _IDS:
            raise AttributeError(name)
        kind, res_name = _IDS[name]
        return rid(kind, res_name, self.sub)


VM_WEB = Ids(SUBSCRIPTION).vm_web


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def new_certificate(days: int = 30) -> tuple[rsa.RSAPrivateKey, x509.Certificate]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "cloudoptics-test-azure")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=days))
        .sign(key, hashes.SHA256())
    )
    return key, cert


# --- the synthetic FOCUS export -----------------------------------------------------------


def focus_rows(
    period: date,
    through: date,
    *,
    sub: str = SUBSCRIPTION,
    currency: str = "EUR",
    usd_per_unit: float = 1.08,
) -> list[dict[str, Any]]:
    """One row per resource and day from the 1st to ``through``, plus one credit."""
    daily = [
        ("vm_web", "Virtual Machines", "Compute", "D4s v5", 4.80, '{"env": "prod", "app": "web"}'),
        ("vm_stopped", "Virtual Machines", "Compute", "D2s v5", 4.00, '"env": "dev"'),
        ("disk_loose", "Storage", "Storage", "P15 LRS Disk", 1.25, ""),
        ("disk_os", "Storage", "Storage", "P10 LRS Disk", 0.65, '{"env": "prod"}'),
        ("pip_idle", "Virtual Network", "Networking", "Standard IPv4 Static Public IP", 0.12, ""),
        ("snap_old", "Storage", "Storage", "Snapshots LRS", 0.40, ""),
        ("", "Bandwidth", "Networking", "Standard Data Transfer Out", 0.30, ""),
    ]
    ids = Ids(sub)
    daily = [(getattr(ids, r) if r else "", *rest) for r, *rest in daily]
    rows: list[dict[str, Any]] = []
    day = period
    while day <= through:
        start = datetime(day.year, day.month, day.day, tzinfo=UTC)
        for resource, meter, category, meter_name, cost, tags in daily:
            rows.append(
                _row(sub, start, resource.lower(), meter, category, meter_name, cost, tags,
                     currency, usd_per_unit, "Usage")
            )  # fmt: skip
        day += timedelta(days=1)
    rows.append(
        _row(sub, datetime(period.year, period.month, 2, tzinfo=UTC), "", "Azure Credit",
             "Other", "Credit", -5.0, "", currency, usd_per_unit, "Credit")
    )  # fmt: skip
    return rows


def _row(
    sub: str,
    start: datetime,
    resource: str,
    meter: str,
    category: str,
    meter_name: str,
    cost: float,
    tags: str,
    currency: str,
    usd_per_unit: float,
    charge: str,
) -> dict[str, Any]:
    end = start + timedelta(days=1)
    first = start.replace(day=1)
    return {
        "BillingAccountId": "/providers/Microsoft.Billing/billingAccounts/12345678",
        "BillingCurrency": currency,
        "BilledCost": round(cost, 6),
        "EffectiveCost": round(cost, 6),
        "ListCost": round(abs(cost) * 1.1, 6) if charge == "Usage" else 0.0,
        "BillingPeriodStart": first.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "ChargeCategory": charge,
        "ChargeClass": "",
        "ChargeDescription": meter_name,
        "ChargePeriodStart": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "ChargePeriodEnd": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "ConsumedQuantity": 24.0 if charge == "Usage" else 0.0,
        "PricingUnit": "1 Hour",
        "ProviderName": "Microsoft",
        "RegionId": REGION if resource else "",
        "ResourceId": resource,
        "ServiceCategory": category,
        "ServiceName": meter if meter != "Virtual Network" else "Virtual Network",
        "SubAccountId": f"/subscriptions/{sub}",
        "SubAccountName": "Production",
        "Tags": tags,
        "x_BilledCostInUsd": round(cost * usd_per_unit, 6),
        "x_EffectiveCostInUsd": round(cost * usd_per_unit, 6),
        "x_SkuMeterCategory": meter,
        "x_SkuMeterName": meter_name,
    }


def rows_table(rows: list[dict[str, Any]]) -> pa.Table:
    return pa.Table.from_pylist(rows)


def encode(rows: list[dict[str, Any]], fmt: str) -> bytes:
    table = rows_table(rows)
    buffer = io.BytesIO()
    if fmt == "parquet":
        pq.write_table(table, buffer)
        return buffer.getvalue()
    pacsv.write_csv(table, buffer)
    return gzip.compress(buffer.getvalue()) if fmt == "csv.gz" else buffer.getvalue()


# --- the fake -----------------------------------------------------------------------------


@dataclass
class Storage:
    resource_id: str
    tags: dict[str, str] = field(default_factory=dict)
    blobs: dict[str, dict[str, bytes]] = field(default_factory=lambda: defaultdict(dict))


@dataclass
class FakeAzure:
    """State plus ``handler`` for ``httpx.MockTransport``."""

    certificate: x509.Certificate
    client_id: str = CLIENT_ID
    authority: str = "https://login.microsoftonline.com"
    directories: dict[str, bool] = field(default_factory=lambda: {DIRECTORY: True})
    # (scope, role) the app holds. Scopes are ARM IDs, lower case.
    roles: set[tuple[str, str]] = field(default_factory=set)
    storage: dict[str, Storage] = field(default_factory=dict)
    exports: dict[str, list[dict[str, Any]]] = field(default_factory=lambda: defaultdict(list))
    resources: list[dict[str, Any]] = field(default_factory=list)
    advisor: dict[str, list[dict[str, Any]]] = field(default_factory=lambda: defaultdict(list))
    cpu: dict[str, tuple[float, float]] = field(default_factory=dict)
    # month ("YYYY-MM") -> subscription -> (native, usd): what Cost Management's query answers
    totals: dict[str, dict[str, tuple[float, float]]] = field(default_factory=dict)
    currency: str = "EUR"
    # Random per fake: workspaces in one test database must not share a verified subscription.
    subscription: str = field(default_factory=lambda: str(uuid.uuid4()))
    calls: list[str] = field(default_factory=list)
    # Answer the next N Cost Management queries with 429 (QPU throttling).
    throttle_queries: int = 0
    tokens_issued: int = 0
    # --- "Connect Azure" (sign in with Microsoft): the signed-in user and what they may do.
    # Our service principal's object ID in the customer's directory (the app token's oid).
    sp_object_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    user_object_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    redirect_uri: str | None = None
    # "owner", or "contributor" (+ "uaa" for User Access Administrator), or "reader".
    user_rights: set[str] = field(default_factory=lambda: {"owner"})
    # Subscriptions the user sees (None: the fake's own subscription).
    user_subscriptions: list[str] | None = None
    # Billing accounts the user sees (Billing Accounts - List items), and whether the user may
    # give billing roles on them (EA enrollment writer / MCA billing account owner).
    user_billing: list[dict[str, Any]] = field(default_factory=list)
    user_billing_rights: bool = True
    codes: dict[str, dict[str, Any]] = field(default_factory=dict)
    user_tokens: list[str] = field(default_factory=list)
    assignments: dict[str, tuple[str, str, str]] = field(default_factory=dict)
    groups: set[str] = field(default_factory=set)
    registered: set[str] = field(default_factory=set)
    writes: list[str] = field(default_factory=list)
    # Answer the next PUT of these step paths (substring) with a 500, once.
    fail_once: set[str] = field(default_factory=set)

    # --- set-up helpers -----------------------------------------------------------------

    @property
    def ids(self) -> Ids:
        return Ids(self.subscription)

    def grant_all(self, sub: str | None = None) -> None:
        sub = sub or self.subscription
        storage_id = self.ids.storage
        for role in ("Reader", "Cost Management Reader"):
            self.roles.add((f"/subscriptions/{sub}", role))
        self.roles.add((storage_id.lower(), "Reader"))
        self.roles.add((f"{storage_id}/blobServices/default/containers/{CONTAINER}".lower(),
                        "Storage Blob Data Reader"))  # fmt: skip

    def add_storage(self, code: str | None) -> Storage:
        store = Storage(self.ids.storage, {"cloudoptics-verify": code} if code else {})
        self.storage[STORAGE] = store
        return store

    def add_export(self, sub: str | None = None, *, folder: str = FOLDER) -> None:
        sub = sub or self.subscription
        # The shape of Exports - List (Cost Management 2026-06-01), FOCUS 1.0r2 dataset.
        scope = f"/subscriptions/{sub}"
        self.exports[scope.lower()].append(
            {
                "name": EXPORT,
                "type": "Microsoft.CostManagement/exports",
                "id": f"{scope}/providers/Microsoft.CostManagement/exports/{EXPORT}",
                "identity": {"type": "SystemAssigned", "principalId": str(uuid.uuid4()),
                             "tenantId": DIRECTORY},
                "location": "centralus",
                "properties": {
                    "format": "Parquet",
                    "compressionMode": "snappy",
                    "dataOverwriteBehavior": "OverwritePreviousReport",
                    "definition": {
                        "type": "FocusCost",
                        "dataSet": {"configuration": {"dataVersion": "1.0r2"},
                                    "granularity": "Daily"},
                        "timeframe": "MonthToDate",
                    },
                    "deliveryInfo": {
                        "destination": {
                            "type": "AzureBlob",
                            "container": CONTAINER,
                            "resourceId": self.ids.storage,
                            "rootFolderPath": folder,
                        }
                    },
                    "partitionData": True,
                },
            }
        )  # fmt: skip

    def add_resources(self, now: datetime = NOW) -> None:
        old = (now - timedelta(days=200)).strftime("%Y-%m-%dT%H:%M:%SZ")
        recent = (now - timedelta(days=60)).strftime("%Y-%m-%dT%H:%M:%SZ")

        def res(id_: str, kind: str, props: dict[str, Any], **extra: Any) -> dict[str, Any]:
            return {
                "id": id_,
                "name": id_.rsplit("/", 1)[1],
                "type": kind,
                "location": REGION,
                "subscriptionId": self.subscription,
                "resourceGroup": GROUP,
                "tags": extra.pop("tags", {}),
                "sku": extra.pop("sku", None),
                "managedBy": extra.pop("managedBy", None),
                "properties": props,
            }

        def vm(state: str, size: str) -> dict[str, Any]:
            return {
                "hardwareProfile": {"vmSize": size},
                "timeCreated": recent,
                "extended": {"instanceView": {"powerState": {"code": f"PowerState/{state}"}}},
            }

        ids = self.ids
        gone = rid("Microsoft.Compute/disks", "gone", self.subscription)
        self.resources = [
            res(ids.vm_web, "Microsoft.Compute/virtualMachines", vm("running", "Standard_D4s_v5"),
                tags={"env": "prod"}),
            res(ids.vm_stopped, "Microsoft.Compute/virtualMachines",
                vm("stopped", "Standard_D2s_v5"), tags={"env": "dev"}),
            res(ids.disk_loose, "Microsoft.Compute/disks",
                {"diskState": "Unattached", "diskSizeGB": 256, "timeCreated": recent},
                sku={"name": "Premium_LRS"}),
            res(ids.disk_os, "Microsoft.Compute/disks",
                {"diskState": "Attached", "diskSizeGB": 128, "timeCreated": recent},
                sku={"name": "Premium_LRS"}, managedBy=ids.vm_web),
            res(ids.pip_idle, "Microsoft.Network/publicIPAddresses",
                {"ipAddress": "20.1.2.3", "publicIPAllocationMethod": "Static"},
                sku={"name": "Standard"}),
            res(ids.snap_old, "Microsoft.Compute/snapshots",
                {"diskSizeGB": 64, "timeCreated": old, "provisioningState": "Succeeded",
                 "creationData": {"sourceResourceId": gone}}),
        ]  # fmt: skip
        self.advisor[self.subscription] = [
            {
                # Recommendations - List (Advisor 2026-10-01). extendedProperties is an open
                # object in the API; these keys are what Advisor returns for this type.
                "id": f"{ids.vm_web}/providers/Microsoft.Advisor/recommendations/adv-1",
                "name": "adv-1",
                "type": "Microsoft.Advisor/recommendations",
                "properties": {
                    "category": "Cost",
                    "impact": "High",
                    "impactedField": "Microsoft.Compute/virtualMachines",
                    "impactedValue": "vm-web",
                    "recommendationStatus": "New",
                    "lastUpdated": "2026-11-19T06:00:00Z",
                    "recommendationTypeId": "e10b1381-5f0a-47ff-8c7b-37bd13d7c974",
                    "shortDescription": {
                        "problem": "Right-size or shutdown underutilized virtual machines",
                        "solution": "Right-size or shutdown underutilized virtual machines",
                    },
                    "resourceMetadata": {"resourceId": ids.vm_web},
                    "extendedProperties": {
                        "currentSku": "Standard_D4s_v5",
                        "targetSku": "Standard_D2s_v5",
                        "savingsAmount": "70",
                        "savingsCurrency": "USD",
                    },
                },
            }
        ]
        self.cpu[ids.vm_web.lower()] = (3.0, 6.0)

    def deliver(
        self,
        period: date,
        through: date,
        *,
        fmt: str = "parquet",
        run_id: str | None = None,
        submitted: datetime | None = None,
        rows: list[dict[str, Any]] | None = None,
        manifest_rows: int | None = None,
        account: str = STORAGE,
        container: str = CONTAINER,
        root: str = FOLDER,
        export: str = EXPORT,
    ) -> str:
        """One export run into the container; returns its run ID."""
        rows = (
            rows
            if rows is not None
            else focus_rows(period, through, sub=self.subscription, currency=self.currency)
        )
        run_id = run_id or str(uuid.uuid4())
        month_end = (period + timedelta(days=32)).replace(day=1) - timedelta(days=1)
        folder = f"{root}/{export}/{period:%Y%m%d}-{month_end:%Y%m%d}/{run_id}"
        name = f"{folder}/part_0_0001.{fmt}"
        blobs = self.storage[account].blobs[container]
        blobs[name] = encode(rows, fmt)
        # The documented manifest.json (improved exports), field for field.
        manifest = {
            "manifestVersion": "2024-04-01",
            "byteCount": len(blobs[name]),
            "blobCount": 1,
            "dataRowCount": len(rows) if manifest_rows is None else manifest_rows,
            "exportConfig": {
                "exportName": export,
                "resourceId": f"/subscriptions/{self.subscription}/providers/"
                f"Microsoft.CostManagement/exports/{export}",
                "dataVersion": "1.0r2",
                "apiVersion": "2026-06-01",
                "type": "FocusCost",
                "timeFrame": "MonthToDate",
                "granularity": "Daily",
            },
            "deliveryConfig": {
                "partitionData": True,
                "dataOverwriteBehavior": "OverwritePreviousReport",
                "fileFormat": "Parquet" if fmt == "parquet" else "Csv",
                "compressionMode": "snappy"
                if fmt == "parquet"
                else ("gzip" if fmt == "csv.gz" else "None"),
                "containerUri": self.storage[account].resource_id,
                "rootFolderPath": root,
            },
            "runInfo": {
                "executionType": "Scheduled",
                "runId": run_id,
                "submittedTime": (submitted or datetime.now(UTC)).isoformat(),
                "startDate": f"{period:%Y-%m-%d}T00:00:00",
                "endDate": f"{month_end:%Y-%m-%d}T00:00:00",
            },
            "blobs": [{"blobName": name, "byteCount": len(blobs[name]), "dataRowCount": len(rows)}],
        }
        blobs[f"{folder}/manifest.json"] = json.dumps(manifest).encode()
        totals = self.totals.setdefault(f"{period:%Y-%m}", {})
        native = sum(r["BilledCost"] for r in rows)
        usd = sum(r.get("x_BilledCostInUsd", r["BilledCost"]) for r in rows)
        sub = rows[0]["SubAccountId"].rsplit("/", 1)[1] if rows else self.subscription
        totals[sub] = (native, usd)
        return run_id

    # --- the transport ------------------------------------------------------------------

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        self.calls.append(f"{request.method} {url.host}{url.path}")
        if url.host == urlsplit(self.authority).hostname:
            if url.path.startswith("/organizations/"):
                return self._user_token(request)
            return self._token(request)
        if self._claims(request).get("idtyp") == "user":
            return self._user_arm(request)
        if url.host.endswith(".blob.core.windows.net"):
            return self._blob(request)
        return self._arm(request)

    def _deny(self, message: str = "The client does not have authorization") -> httpx.Response:
        return httpx.Response(
            403, json={"error": {"code": "AuthorizationFailed", "message": message}}
        )

    def _has(self, scope: str, role: str) -> bool:
        scope = scope.lower()
        return any(r == role and (scope == s or scope.startswith(s + "/")) for s, r in self.roles)

    def _caller(self, request: httpx.Request, resource: str) -> str | None:
        """The directory of a valid app-only token for ``resource``."""
        payload = self._claims(request)
        if payload.get("idtyp") != "app" or payload.get("aud") != resource:
            return None
        return str(payload.get("tid"))

    def _claims(self, request: httpx.Request) -> dict[str, Any]:
        auth = request.headers.get("authorization", "")
        if not auth.startswith("Bearer "):
            return {}
        token = auth[len("Bearer ") :]
        if token.count(".") != 2:
            return {}
        try:
            data = json.loads(b64url_decode(token.split(".")[1]))
        except ValueError:
            return {}
        if data.get("idtyp") == "user" and token not in self.user_tokens:
            return {}
        return data if isinstance(data, dict) else {}

    def _token(self, request: httpx.Request) -> httpx.Response:
        directory = request.url.path.strip("/").split("/")[0]
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}

        def refuse(code: str, text: str) -> httpx.Response:
            # The documented error body: error, error_description, error_codes, trace IDs.
            return httpx.Response(
                400,
                json={
                    "error": "invalid_request",
                    "error_description": f"AADSTS{code}: {text}\r\nTrace ID: x\r\n"
                    "Correlation ID: y\r\nTimestamp: 2026-11-20 10:00:00Z",
                    "error_codes": [int(code)],
                    "timestamp": "2026-11-20 10:00:00Z",
                    "trace_id": "x",
                    "correlation_id": "y",
                },
            )

        if directory not in self.directories:
            return refuse("90002", f"Tenant '{directory}' not found.")
        if form.get("client_id") != self.client_id:
            return refuse("700016", "Application not found.")
        if (
            form.get("client_assertion_type")
            != "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
        ):
            return refuse("7000215", "Invalid client secret provided.")
        problem = self._check_assertion(form.get("client_assertion", ""), str(request.url))
        if problem:
            return refuse("700027", problem)
        if not self.directories[directory]:
            return refuse("700016", f"Application with identifier '{self.client_id}' was not "
                          f"found in the directory '{directory}'.")  # fmt: skip
        resource = form.get("scope", "").removesuffix("/.default")
        self.tokens_issued += 1
        # An app-only token: oid is our service principal in that directory.
        token = jwt({"aud": resource, "tid": directory, "oid": self.sp_object_id,
                     "idtyp": "app", "appid": self.client_id})  # fmt: skip
        return httpx.Response(
            200, json={"access_token": token, "expires_in": 3599, "token_type": "Bearer"}
        )

    def _check_assertion(self, assertion: str, url: str) -> str | None:
        try:
            head, body, sig = assertion.split(".")
            header = json.loads(b64url_decode(head))
            claims = json.loads(b64url_decode(body))
        except ValueError:
            return "Client assertion is not a JWT."
        if header.get("alg") != "PS256":
            return "Unsupported alg."
        if header.get("x5t#S256") != b64url(self.certificate.fingerprint(hashes.SHA256())):
            return "Certificate thumbprint not registered on the app."
        public = self.certificate.public_key()
        assert isinstance(public, rsa.RSAPublicKey)
        try:
            public.verify(
                b64url_decode(sig),
                f"{head}.{body}".encode(),
                padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=32),
                hashes.SHA256(),
            )
        except InvalidSignature:
            return "Signature verification failed."
        now = time.time()
        if claims.get("aud") != url.split("?")[0]:
            return "Wrong audience."
        if claims.get("iss") != self.client_id or claims.get("sub") != self.client_id:
            return "Wrong issuer."
        if not (claims.get("nbf", 0) <= now < claims.get("exp", 0)) or claims["exp"] - now > 3600:
            return "Assertion expired or too long."
        if not claims.get("jti"):
            return "No jti."
        return None

    def _arm(self, request: httpx.Request) -> httpx.Response:
        directory = self._caller(request, "https://management.azure.com")
        if directory is None:
            return httpx.Response(
                401, json={"error": {"code": "InvalidAuthenticationToken", "message": "x"}}
            )
        path = request.url.path.rstrip("/")
        lowered = path.lower()
        body = json.loads(request.content) if request.content else {}
        if m := re.fullmatch(r"/subscriptions/([0-9a-f-]+)", lowered):
            if not self._has(path, "Reader"):
                return self._deny()
            return httpx.Response(
                200,
                json={
                    "id": f"/subscriptions/{m.group(1)}",
                    "subscriptionId": m.group(1),
                    "tenantId": DIRECTORY,
                    "displayName": "Production",
                    "state": "Enabled",
                    "authorizationSource": "RoleBased",
                },
            )
        if (
            lowered.startswith("/providers/microsoft.billing/billingaccounts/")
            and lowered.count("/") == 4
        ):
            return httpx.Response(200, json={"name": path.rsplit("/", 1)[1]}) if self._has(
                path, "Billing account reader") else self._deny()  # fmt: skip
        if lowered.endswith("/providers/microsoft.costmanagement/exports"):
            scope = path[: -len("/providers/Microsoft.CostManagement/exports")]
            if not self._has(scope, "Cost Management Reader"):
                return self._deny()
            return httpx.Response(200, json={"value": self.exports.get(scope.lower(), [])})
        if lowered.endswith("/providers/microsoft.costmanagement/query"):
            scope = path[: -len("/providers/Microsoft.CostManagement/query")]
            if not self._has(scope, "Cost Management Reader"):
                return self._deny()
            if self.throttle_queries:
                # Cost Management's QPU limit: 429 and how long to back off.
                self.throttle_queries -= 1
                return httpx.Response(
                    429,
                    headers={"x-ms-ratelimit-microsoft.costmanagement-qpu-retry-after": "0"},
                    json={"error": {"code": "429", "message": "Too many requests."}},
                )
            return httpx.Response(
                200,
                json={
                    "id": f"{scope}/providers/Microsoft.CostManagement/query/{uuid.uuid4()}",
                    "name": str(uuid.uuid4()),
                    "type": "Microsoft.CostManagement/query",
                    "properties": self._query(body),
                },
            )
        if lowered == "/providers/microsoft.resourcegraph/resources":
            subs = [s.lower() for s in body.get("subscriptions", [])]
            if not all(self._has(f"/subscriptions/{s}", "Reader") for s in subs):
                return self._deny()
            data = [r for r in self.resources if r["subscriptionId"].lower() in subs]
            return httpx.Response(
                200,
                json={
                    "totalRecords": len(data),
                    "count": len(data),
                    "resultTruncated": "false",
                    "facets": [],
                    "data": data,
                },
            )
        if m := re.fullmatch(
            r"/subscriptions/([0-9a-f-]+)/providers/microsoft\.advisor/recommendations", lowered
        ):
            if not self._has(f"/subscriptions/{m.group(1)}", "Reader"):
                return self._deny()
            return httpx.Response(200, json={"value": self.advisor.get(m.group(1), [])})
        if lowered.endswith("/providers/microsoft.insights/metrics"):
            vm = path[: -len("/providers/Microsoft.Insights/metrics")]
            if not self._has(vm, "Reader"):
                return self._deny()
            return httpx.Response(200, json=self._metrics(vm.lower(), request))
        for store in self.storage.values():
            if lowered == store.resource_id.lower():
                if not self._has(path, "Reader"):
                    return self._deny()
                return httpx.Response(
                    200,
                    json={
                        "id": store.resource_id,
                        "name": STORAGE,
                        "type": "Microsoft.Storage/storageAccounts",
                        "location": REGION,
                        "kind": "StorageV2",
                        "sku": {"name": "Standard_LRS", "tier": "Standard"},
                        "tags": store.tags,
                        "properties": {"provisioningState": "Succeeded"},
                    },
                )
        return self._deny(f"Unknown call {request.method} {path}")

    def _query(self, body: dict[str, Any]) -> dict[str, Any]:
        dataset = body.get("dataset") or {}
        if body.get("timeframe") == "MonthToDate":
            month = f"{datetime.now(UTC):%Y-%m}"
            native, usd = (0.0, 0.0)
            for n, u in self.totals.get(month, {}).values():
                native, usd = native + n, usd + u
            day = int(f"{datetime.now(UTC):%Y%m%d}")
            return {
                "columns": [{"name": "Cost"}, {"name": "CostUSD"}, {"name": "UsageDate"},
                            {"name": "ServiceName"}, {"name": "Currency"}],
                "rows": [[native, usd, day, "Virtual Machines", self.currency]] if native else [],
            }  # fmt: skip
        month = str(body["timePeriod"]["from"])[:7]
        assert dataset.get("granularity") == "None"
        return {
            "columns": [{"name": "Cost"}, {"name": "SubscriptionId"}, {"name": "Currency"}],
            "rows": [[n, s, self.currency] for s, (n, _) in self.totals.get(month, {}).items()],
        }

    def _metrics(self, vm: str, request: httpx.Request) -> dict[str, Any]:
        avg, peak = self.cpu.get(vm, (40.0, 90.0))
        span = request.url.params.get("timespan", "")
        start = datetime.fromisoformat(span.split("/")[0].replace("Z", "+00:00"))
        points = [
            {"timeStamp": (start + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ"),
             "average": avg, "maximum": peak}
            for h in range(14 * 24)
        ]  # fmt: skip
        # Metrics - List (Monitor 2023-10-01).
        return {
            "cost": 0,
            "timespan": span,
            "interval": "PT1H",
            "value": [
                {
                    "id": f"{vm}/providers/Microsoft.Insights/metrics/Percentage CPU",
                    "type": "Microsoft.Insights/metrics",
                    "name": {"value": "Percentage CPU", "localizedValue": "Percentage CPU"},
                    "unit": "Percent",
                    "timeseries": [{"metadatavalues": [], "data": points}],
                    "errorCode": "Success",
                }
            ],
            "namespace": "Microsoft.Compute/virtualMachines",
            "resourceregion": REGION,
        }

    def _blob(self, request: httpx.Request) -> httpx.Response:
        if self._caller(request, "https://storage.azure.com") is None:
            return httpx.Response(401, headers={"x-ms-error-code": "InvalidAuthenticationInfo"})
        account = request.url.host.split(".")[0]
        store = self.storage.get(account)
        parts = request.url.path.lstrip("/").split("/", 1)
        container = parts[0]
        if store is None:
            return httpx.Response(404, headers={"x-ms-error-code": "ResourceNotFound"})
        scope = f"{store.resource_id}/blobServices/default/containers/{container}"
        if not self._has(scope, "Storage Blob Data Reader"):
            return httpx.Response(
                403, headers={"x-ms-error-code": "AuthorizationPermissionMismatch"}
            )
        blobs = store.blobs.get(container, {})
        if len(parts) == 1 or not parts[1]:
            prefix = request.url.params.get("prefix", "")
            items = "".join(
                f"<Blob><Name>{escape(n)}</Name><Properties><Last-Modified>Wed, 20 Nov 2026 "
                f"06:00:00 GMT</Last-Modified><Content-Length>{len(b)}</Content-Length>"
                "<BlobType>BlockBlob</BlobType></Properties></Blob>"
                for n, b in sorted(blobs.items())
                if n.startswith(prefix)
            )
            xml = (
                '<?xml version="1.0" encoding="utf-8"?><EnumerationResults '
                f'ServiceEndpoint="https://{account}.blob.core.windows.net/" '
                f'ContainerName="{container}"><Prefix>{escape(prefix)}</Prefix>'
                f"<Blobs>{items}</Blobs><NextMarker /></EnumerationResults>"
            )
            return httpx.Response(
                200, content=xml.encode(), headers={"content-type": "application/xml"}
            )
        name = unquote(parts[1])
        if name not in blobs:
            return httpx.Response(404, headers={"x-ms-error-code": "BlobNotFound"})
        return httpx.Response(200, content=blobs[name])

    # --- "Connect Azure": the sign-in and what the signed-in user creates -------------------

    def authorize(self, query: dict[str, str], *, approve: bool = True) -> str:
        """Microsoft's sign-in and consent page (authorization code flow): the user signs in
        and approves; returns the URL the browser is sent back to."""
        redirect = query.get("redirect_uri", "")
        if query.get("client_id") != self.client_id:
            raise ValueError("AADSTS700016: application not found")
        if self.redirect_uri is not None and redirect != self.redirect_uri:
            raise ValueError("AADSTS50011: redirect URI mismatch")
        if query.get("response_type") != "code":
            raise ValueError("unsupported_response_type")
        scopes = query.get("scope", "").split()
        if scopes != ["https://management.azure.com/user_impersonation"]:
            raise ValueError(f"unexpected scope {scopes}")
        if query.get("code_challenge_method") != "S256" or not query.get("code_challenge"):
            raise ValueError("PKCE S256 expected")
        back = {"state": query["state"]} if "state" in query else {}
        if not approve:
            return f"{redirect}?{urlencode({'error': 'access_denied', **back})}"
        code = "0.A" + uuid.uuid4().hex + uuid.uuid4().hex
        self.codes[code] = {"redirect_uri": redirect, "challenge": query["code_challenge"]}
        return f"{redirect}?{urlencode({'code': code, **back})}"

    def _user_token(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}

        def refuse(error: str, code: str, text: str) -> httpx.Response:
            return httpx.Response(
                400,
                json={"error": error, "error_description": f"AADSTS{code}: {text}",
                      "error_codes": [int(code)]},
            )  # fmt: skip

        if form.get("grant_type") != "authorization_code":
            return refuse("unsupported_grant_type", "70003", "grant type")
        if form.get("client_id") != self.client_id:
            return refuse("unauthorized_client", "700016", "Application not found.")
        problem = self._check_assertion(form.get("client_assertion", ""), str(request.url))
        if problem:
            return refuse("invalid_client", "700027", problem)
        grant = self.codes.pop(form.get("code", ""), None)
        if grant is None:
            return refuse("invalid_grant", "70008", "The provided authorization code expired.")
        if grant["redirect_uri"] != form.get("redirect_uri"):
            return refuse("invalid_grant", "50011", "redirect_uri mismatch")
        digest = hashlib.sha256(form.get("code_verifier", "").encode()).digest()
        if b64url(digest) != grant["challenge"]:
            return refuse("invalid_grant", "501481", "The Code_Verifier does not match.")
        token = jwt({"aud": "https://management.azure.com", "tid": DIRECTORY,
                     "oid": self.user_object_id, "idtyp": "user", "scp": "user_impersonation",
                     "jti": uuid.uuid4().hex})  # fmt: skip
        self.user_tokens.append(token)
        # No refresh_token: offline_access was not asked for.
        return httpx.Response(
            200,
            json={"token_type": "Bearer",
                  "scope": "https://management.azure.com/user_impersonation",
                  "expires_in": 3599, "access_token": token},
        )  # fmt: skip

    def _can(self, right: str) -> bool:
        rights = self.user_rights
        if "owner" in rights:
            return True
        if right == "assign":
            return "uaa" in rights
        if right == "write":
            return "contributor" in rights
        return True

    def _user_deny(self, action: str, scope: str) -> httpx.Response:
        # The documented AuthorizationFailed shape (Troubleshoot Azure RBAC).
        message = (
            f"The client with object id '{self.user_object_id}' does not have authorization "
            f"to perform action '{action}' over scope '{scope}' or the scope is invalid."
        )
        return httpx.Response(
            403, json={"error": {"code": "AuthorizationFailed", "message": message}}
        )

    def _user_arm(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.rstrip("/")
        low = path.lower()
        method = request.method
        body = json.loads(request.content) if request.content else {}
        version = request.url.params.get("api-version", "")
        for marker in list(self.fail_once):
            if marker in low and method in ("PUT", "POST", "PATCH"):
                self.fail_once.discard(marker)
                return httpx.Response(
                    500, json={"error": {"code": "InternalServerError", "message": "Try again."}}
                )
        if method != "GET":
            self.writes.append(f"{method} {path}?api-version={version}")
        subs = self.user_subscriptions
        if subs is None:
            subs = [self.subscription]
        if method == "GET" and low == "/subscriptions":
            return httpx.Response(200, json={"value": [
                {"id": f"/subscriptions/{s}", "subscriptionId": s, "tenantId": DIRECTORY,
                 "displayName": f"Subscription {s[:4]}", "state": "Enabled",
                 "authorizationSource": "RoleBased"} for s in subs]})  # fmt: skip
        if method == "GET" and low == "/providers/microsoft.billing/billingaccounts":
            return httpx.Response(200, json={"value": self.user_billing})
        if m := re.fullmatch(
            r"(.+)/providers/microsoft\.authorization/roleassignments/([0-9a-f-]{36})", low
        ):
            return self._assign(m.group(1), m.group(2), body, version)
        if m := re.fullmatch(
            r"/subscriptions/([0-9a-f-]+)/providers/microsoft\.costmanagementexports/register",
            low,
        ):
            if not self._can("write"):
                return self._user_deny("Microsoft.CostManagementExports/register/action", path)
            self.registered.add(m.group(1))
            return httpx.Response(200, json={"namespace": "Microsoft.CostManagementExports",
                                             "registrationState": "Registered"})  # fmt: skip
        if m := re.fullmatch(r"/subscriptions/([0-9a-f-]+)/resourcegroups/([^/]+)", low):
            if not self._can("write"):
                return self._user_deny(
                    "Microsoft.Resources/subscriptions/resourceGroups/write", path
                )
            created = low not in self.groups
            self.groups.add(low)
            return httpx.Response(201 if created else 200, json={
                "id": path, "name": m.group(2), "location": body.get("location"),
                "properties": {"provisioningState": "Succeeded"}})  # fmt: skip
        if m := re.fullmatch(
            r"(/subscriptions/[0-9a-f-]+/resourcegroups/[^/]+)/providers/microsoft\.storage/"
            r"storageaccounts/([a-z0-9]{3,24})(/blobservices/default/containers/([a-z0-9-]+))?",
            low,
        ):
            return self._storage_put(path, m.group(1), m.group(2), m.group(4), body)
        if low.endswith("/operations/storage-create"):
            return httpx.Response(200, json={"properties": {"provisioningState": "Succeeded"}})
        if low.endswith("/providers/microsoft.resources/tags/default") and method == "PATCH":
            target = low[: -len("/providers/microsoft.resources/tags/default")]
            store = next(
                (v for v in self.storage.values() if v.resource_id.lower() == target), None
            )
            if store is None:
                return httpx.Response(
                    404, json={"error": {"code": "ResourceNotFound", "message": "x"}}
                )
            if not self._can("write"):
                return self._user_deny("Microsoft.Resources/tags/write", path)
            assert body.get("operation") == "Merge"
            store.tags.update(body["properties"]["tags"])
            return httpx.Response(200, json={"id": path, "properties": {"tags": store.tags}})
        if m := re.fullmatch(
            r"(.+)/providers/microsoft\.costmanagement/exports/([^/]+)(/run)?", low
        ):
            return self._export_call(method, m.group(1), m.group(2), bool(m.group(3)), body)
        if m := re.fullmatch(
            r"/providers/microsoft\.billing/billingaccounts/([^/]+)/"
            r"(billingroleassignments/[^/]+|createbillingroleassignment)",
            low,
        ):
            return self._billing_role(m.group(1), body)
        return httpx.Response(
            404, json={"error": {"code": "NotFound", "message": f"{method} {path}"}}
        )

    def _assign(self, scope: str, name: str, body: dict[str, Any], version: str) -> httpx.Response:
        props = body.get("properties") or {}
        if version != "2022-04-01" or props.get("principalType") != "ServicePrincipal":
            return httpx.Response(400, json={"error": {"code": "InvalidRequest", "message": "x"}})
        if not self._can("assign"):
            return self._user_deny("Microsoft.Authorization/roleAssignments/write", scope)
        if props.get("principalId") != self.sp_object_id:
            message = f"Principal {props.get('principalId')} does not exist in the directory."
            return httpx.Response(
                400, json={"error": {"code": "PrincipalNotFound", "message": message}}
            )
        role = ROLE_IDS.get(str(props.get("roleDefinitionId", "")).rsplit("/", 1)[-1])
        if role is None:
            return httpx.Response(
                400, json={"error": {"code": "RoleDefinitionDoesNotExist", "message": "x"}}
            )
        key = (scope, role, str(props["principalId"]))
        other = next((n for n, v in self.assignments.items() if v == key and n != name), None)
        if other:
            return httpx.Response(409, json={"error": {"code": "RoleAssignmentExists",
                                  "message": "The role assignment already exists."}})  # fmt: skip
        created = name not in self.assignments
        self.assignments[name] = key
        self.roles.add((scope, role))
        return httpx.Response(201 if created else 200, json={
            "id": f"{scope}/providers/Microsoft.Authorization/roleAssignments/{name}",
            "name": name, "type": "Microsoft.Authorization/roleAssignments",
            "properties": {**props, "scope": scope}})  # fmt: skip

    def _storage_put(
        self, path: str, group: str, account: str, container: str | None, body: dict[str, Any]
    ) -> httpx.Response:
        if not self._can("write"):
            return self._user_deny("Microsoft.Storage/storageAccounts/write", path)
        if group not in self.groups:
            return httpx.Response(
                404, json={"error": {"code": "ResourceGroupNotFound", "message": "x"}}
            )
        store = self.storage.get(account)
        if container is None:
            props = body.get("properties") or {}
            assert props.get("supportsHttpsTrafficOnly") is True
            assert props.get("allowBlobPublicAccess") is False
            assert props.get("minimumTlsVersion") == "TLS1_2"
            if store is not None:
                return httpx.Response(200, json={"id": store.resource_id, "name": account})
            sub, rg = group.split("/")[2], group.split("/")[4]
            resource_id = (f"/subscriptions/{sub}/resourceGroups/{rg}/providers/"
                           f"Microsoft.Storage/storageAccounts/{account}")  # fmt: skip
            self.storage[account] = Storage(resource_id)
            # Asynchronous create: 202, and the Location answers when it is done.
            return httpx.Response(202, headers={
                "location": f"https://management.azure.com/subscriptions/{sub}/providers/"
                "Microsoft.Storage/locations/westeurope/asyncoperations/operations/storage-create",
                "retry-after": "0"})  # fmt: skip
        if store is None:
            return httpx.Response(404, json={"error": {"code": "ResourceNotFound", "message": "x"}})
        if (body.get("properties") or {}).get("publicAccess") != "None":
            return httpx.Response(400, json={"error": {"code": "InvalidRequest", "message": "x"}})
        created = container not in store.blobs
        store.blobs.setdefault(container, {})
        return httpx.Response(201 if created else 200, json={"name": container})

    def _export_call(
        self, method: str, scope: str, name: str, run: bool, body: dict[str, Any]
    ) -> httpx.Response:
        exports = self.exports[scope]
        current = next((e for e in exports if e["name"] == name), None)
        if run:
            if current is None:
                return httpx.Response(404, json={"error": {"code": "NotFound", "message": "x"}})
            self._run(current)
            return httpx.Response(200)
        if method == "GET":
            if current is None:
                return httpx.Response(404, json={"error": {"code": "NotFound", "message": "x"}})
            return httpx.Response(200, json=current)
        if not self._can("write"):
            return self._user_deny("Microsoft.CostManagement/exports/write", scope)
        dest = body["properties"]["deliveryInfo"]["destination"]
        storage_sub = dest["resourceId"].split("/")[2].lower()
        if storage_sub not in self.registered:
            message = "Register the Microsoft.CostManagementExports resource provider."
            return httpx.Response(
                400, json={"error": {"code": "RPNotRegistered", "message": message}}
            )
        if current is not None and body.get("eTag") != current["eTag"]:
            return httpx.Response(
                412, json={"error": {"code": "PreconditionFailed", "message": "eTag"}}
            )
        props = body["properties"]
        definition = props["definition"]
        assert definition["type"] == "FocusCost" and definition["timeframe"] == "MonthToDate"
        assert props["format"] == "Parquet" and props["partitionData"] is True
        assert props["schedule"]["recurrence"] == "Daily"
        record = {"name": name, "type": "Microsoft.CostManagement/exports",
                  "id": f"{scope}/providers/Microsoft.CostManagement/exports/{name}",
                  "eTag": f'"{uuid.uuid4()}"', "properties": props}  # fmt: skip
        if current is not None:
            exports.remove(current)
        exports.append(record)
        return httpx.Response(201 if current is None else 200, json=record)

    def _run(self, export: dict[str, Any]) -> None:
        """Run now: last month's and this month's files land in the export's container."""
        dest = export["properties"]["deliveryInfo"]["destination"]
        account = dest["resourceId"].rsplit("/", 1)[1]
        today = datetime.now(UTC).date()
        this = today.replace(day=1)
        last = (this - timedelta(days=1)).replace(day=1)
        scope = re.match(r"/subscriptions/([0-9a-f-]+)/", export["id"].lower())
        sub = scope.group(1) if scope else self.subscription
        for month, through in ((last, this - timedelta(days=1)),
                               (this, max(this, today - timedelta(days=1)))):  # fmt: skip
            rows = focus_rows(month, through, sub=sub, currency=self.currency)
            self.deliver(month, through, account=account, container=dest["container"],
                         root=dest["rootFolderPath"], export=export["name"], rows=rows)  # fmt: skip

    def _billing_role(self, account: str, body: dict[str, Any]) -> httpx.Response:
        props = body.get("properties") or body
        if not self.user_billing_rights:
            return httpx.Response(
                403, json={"error": {"code": "AuthorizationFailed", "message": "Not allowed."}}
            )
        if props.get("principalId") != self.sp_object_id:
            message = "The provided principal Tenant Id and principal Object Id are not valid"
            return httpx.Response(
                400, json={"error": {"code": "InvalidPrincipal", "message": message}}
            )
        self.roles.add((f"/providers/microsoft.billing/billingaccounts/{account}",
                        "Billing account reader"))  # fmt: skip
        return httpx.Response(200, json={"name": str(uuid.uuid4()), "properties": props})


def jwt(payload: dict[str, Any]) -> str:
    """An unsigned JWT-shaped token (the fake checks its own tokens by lookup and claims)."""
    head = b64url(json.dumps({"typ": "JWT", "alg": "RS256", "kid": "fake"}).encode())
    return f"{head}.{b64url(json.dumps(payload).encode())}.{b64url(uuid.uuid4().bytes)}"


def install() -> tuple[FakeAzure, Any]:
    """A fake with its certificate, wired into the plug-in. Returns (fake, undo)."""
    from cloudoptics.platform.settings import get_settings
    from cloudoptics.providers.azure import client
    from cloudoptics.providers.azure.credentials import CertificateAssertion

    key, cert = new_certificate()
    fake = FakeAzure(certificate=cert)
    settings = get_settings()
    before = settings.azure_client_id
    settings.azure_client_id = CLIENT_ID
    client.set_transport(fake.transport(), CertificateAssertion(key, cert))

    def undo() -> None:
        settings.azure_client_id = before
        client.set_transport(None)

    return fake, undo
