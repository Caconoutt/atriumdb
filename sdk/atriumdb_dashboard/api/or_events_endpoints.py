# AtriumDB is a timeseries database software designed to best handle the unique features and
# challenges that arise from clinical waveform data.
#     Copyright (C) 2023  The Hospital for Sick Children
#
#     This program is free software: you can redistribute it and/or modify
#     it under the terms of the GNU General Public License as published by
#     the Free Software Foundation, either version 3 of the License, or
#     (at your option) any later version.
#
#     This program is distributed in the hope that it will be useful,
#     but WITHOUT ANY WARRANTY; without even the implied warranty of
#     MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#     GNU General Public License for more details.
#
#     You should have received a copy of the GNU General Public License
#     along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""FastAPI router listing the OR events a cohort window can be anchored on.

Shares the SDK provider in :mod:`atriumdb_dashboard.api.dependencies` with the
other dashboard routers.
"""

from fastapi import APIRouter, Depends

from atriumdb import AtriumSDK
from atriumdb_dashboard.api.dependencies import get_sdk_instance
from atriumdb_dashboard.or_events import list_or_events

router = APIRouter()


@router.get("/or-events")
def get_or_events(sdk: AtriumSDK = Depends(get_sdk_instance)):
    """List the OR event keys for the query builder's event buttons.

    :return: ``{"available": bool, "events": [{"key", "label", "edge"}]}``;
        ``available`` is ``False`` until OR labels have been ingested.
    """
    return list_or_events(sdk)
