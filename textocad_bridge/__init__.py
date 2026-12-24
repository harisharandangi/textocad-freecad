# SPDX-License-Identifier: LGPL-2.1-or-later
# SPDX-FileCopyrightText: 2026 GadiDokan Private Limited
"""TextoCAD bridge for FreeCAD (X1): the host adapter of the CAD host bridge contract.

The contract is authored in packages/cad-bridge (zod) and shipped here as ``contract.schema.json``. This
package
holds no TextoCAD document logic: FreeCAD owns its native document and feature tree, TextoCAD sends typed
proposals
that run here inside FreeCAD transactions.
"""

ADAPTER_VERSION = "0.2.0"
