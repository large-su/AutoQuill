"""Known official installers for rollback when GitHub release queries are unavailable.

Matched against the published EXE digest, its checksum and the local release build.
"""

ROLLBACK_CATALOG = {
    "7.3.1": {
        "size": 44704226,
        "sha256": "429744460ed73b3df5aa6d78ddb90f1da55d8781784c75bde2a4c25b1710f475"
    },
    "7.3.0": {
        "size": 44680526,
        "sha256": "9aba86fe5f5dca096d8c88a74dc2a10c940b44558d3692e04b70ade4ee616d53"
    },
    "7.2.0": {
        "size": 44470201,
        "sha256": "722060f1b91e7278457734368c6a063b22c6f75fed701b4dc065c86e8586f024"
    },
    "7.1.0": {
        "size": 44407024,
        "sha256": "8062a66ee3ca1be434b877e91b8580ce5d4fe792e558d0062611adc31b05b325"
    },
    "7.0.1": {
        "size": 44396661,
        "sha256": "903ac9619c0d9e680d52e927222636b82e7a6b1deba2e17dc0736d27ac458b10"
    },
    "7.0.0": {
        "size": 44383239,
        "sha256": "da70226e17833eaea99bff4872ceb9331c4a33943d715e417fbda5f302389955"
    }
}
