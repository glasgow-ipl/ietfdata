# Copyright (C) 2025-2026 University of Glasgow
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions
# are met:
#
# 1. Redistributions of source code must retain the above copyright notice,
#    this list of conditions and the following disclaimer.
#
# 2. Redistributions in binary form must reproduce the above copyright
#    notice, this list of conditions and the following disclaimer in the
#    documentation and/or other materials provided with the distribution.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
# AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
# IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE
# ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE
# LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR
# CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF
# SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS
# INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN
# CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE)
# ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
# POSSIBILITY OF SUCH DAMAGE.

import copy
import json
import logging
import os
import pprint
import re
import requests
import sqlite3
import sys
import time

from abc               import ABC, abstractmethod
from datetime          import date, datetime, timedelta, timezone
from typing            import List, Optional, Tuple, Dict, Iterator, Type, TypeVar, Any, Generic
from typing_extensions import Self
from itertools         import combinations

from ietfdata.datatracker_types import *

# =================================================================================================
# Base class

class DTBackend(ABC):
    _log         : logging.Logger   # Private
    _session     : requests.Session # Private
    _ua          : str              # Private
    _multi_delay : float            # Private
    _base_url    : str              # Private


    @abstractmethod
    def __init__(self) -> None:
        logging.getLogger('requests').setLevel('ERROR')
        logging.getLogger("urllib3").setLevel('ERROR')
        logging.basicConfig(level=os.getenv("IETFDATA_LOGLEVEL", default="INFO"))
        self._log         = logging.getLogger("ietfdata")
        self._session     = requests.Session()
        self._ua          = "glasgow-ietfdata/0.9.2" # Update when making a new release
        self._multi_delay = 0.05
        self._base_url    = os.environ.get("IETFDATA_DT_URL", "https://datatracker.ietf.org")



    @abstractmethod
    def update(self) -> None:
        pass


    @abstractmethod
    def datatracker_get_single(self, obj_uri: URI) -> Optional[Dict[str, Any]]:
        pass


    @abstractmethod
    def datatracker_get_multi(self, get_uri: URI, order_by: Optional[str] = None) -> Iterator[Dict[Any, Any]]:
        pass


    def _dt_fetch(self, endpoint: str) -> Optional[Dict[str, Any]]:
        """
        Private helper method.
        Fetch data for a single API endpoint from the datatracker.
        """
        retry_delay = 1.875
        while True:
            try:
                # Rate limit the fetch of large amounts of data
                time.sleep(self._multi_delay)

                r = self._session.get(self._base_url + endpoint, headers={'User-Agent': self._ua}, verify=True, stream=False)
                if r.status_code == 200:
                    self._log.debug(f"_dt_fetch: {r.status_code} {endpoint}")
                    res = r.json() # type: Dict[str,Any]
                    return res
                elif r.status_code == 400:
                    self._log.error(f"_dt_fetch: {r.status_code} {endpoint}")
                    sys.exit(1)
                elif r.status_code == 404:
                    self._log.warning(f"_dt_fetch: {r.status_code} {endpoint}")
                    return None
                elif r.status_code == 429:
                    retry_after = int(r.headers['Retry-After']) 
                    if retry_after != 0:
                        self._log.warning(f"_dt_fetch: {r.status_code} {endpoint} (retry in {retry_after}s)")
                        time.sleep(retry_after)
                        # Increase the delay between repeated fetches, to try to avoid
                        # rate limiting in future:
                        self._multi_delay *= 1.1
                    else:
                        # Some versions of the datatracker incorrectly send 429 with "Retry-After: 0".
                        # Handle this with an exponential backoff.
                        self._log.warning(f"_dt_fetch: {r.status_code} {endpoint} (retry in {retry_delay})s (implicit)")
                        if retry_delay > 60:
                            self._log.error(f"_dt_fetch: retry limit exceeded")
                            sys.exit(1)
                        time.sleep(retry_delay)
                        retry_delay *= 2
                else:
                    self._log.warning(f"_dt_fetch: {r.status_code} {endpoint} (retry in {retry_delay}s)")
                    if retry_delay > 60:
                        self._log.error(f"_dt_fetch: retry limit exceeded")
                        sys.exit(1)
                    time.sleep(retry_delay)
                    retry_delay *= 2
            except requests.exceptions.ConnectionError:
                self._log.warning(f"_dt_fetch: connection error, will retry in {retry_delay}s")
                if retry_delay > 60:
                    self._log.error(f"_dt_fetch: retry limit exceeded")
                    sys.exit(1)
                time.sleep(retry_delay)
                retry_delay *= 2


    def _dt_fetch_multi(self, endpoint: str) -> Iterator[Dict[str, Any]]:
        """
        Private helper method.
        Fetch data for multiple API endpoints from the datatracker.
        """
        self._log.debug(f"_dt_fetch_multi: {endpoint}")
        uri = endpoint
        while uri is not None:
            r = self._dt_fetch(uri)
            if r is None:
                # Sometimes the datatracker will return a 404 error for a URL returned
                # in the r["meta"]["next"] field of the previous value. An example, at
                # the time of writing is /api/v1/review/historicalunavailableperiod/?limit=20&offset=300
                # This appears to be due to corrupt values in the database.
                # In the following, we attempt to correct for this, by fetching
                # the items in the query one-by-one, returning any that succeed.
                # If any succeed, we then construct an appropriate next URL and 
                # continue the multi fetch.
                if "?limit=" in uri and "&offset=" in uri:
                    self._log.warning(f"_dt_fetch_multi: cannot fetch {uri} - trying individual")
                    found_some = False
                    limit_pos  = uri.find("?limit=")
                    offset_pos = uri.find("&offset=")
                    base   = uri[:limit_pos-1]
                    limit  = int(uri[limit_pos+7:offset_pos])
                    offset = int(uri[offset_pos+8:])
                    for index in range(offset, offset+limit):
                        item_uri = f"{base}/?limit=1&offset={index}"
                        r = self._dt_fetch(item_uri)
                        if r is not None:
                            found_some = True
                            for obj in r["objects"]:
                                yield obj
                    if not found_some:
                        break
                    uri = f"{base}/?limit={limit}&offset={offset+limit}"
                else:
                    break
            else:
                for obj in r["objects"]:
                    yield obj
                uri = r["meta"]["next"]




# =================================================================================================
# Backend for live access to the datatracker:

class DTBackendLive(DTBackend):
    def __init__(self) -> None:
        super().__init__()
        self._log.info(f"DTBackendLive at {self._base_url}")


    def update(self) -> None:
        pass


    def datatracker_get_single(self, obj_uri: URI) -> Optional[Dict[str, Any]]:
        self._log.debug(f"datatracker_get_single: {obj_uri}")
        return self._dt_fetch(str(obj_uri))


    def datatracker_get_multi(self, obj_uri: URI, order_by: Optional[str] = None) -> Iterator[Dict[Any, Any]]:
        self._log.debug(f"datatracker_get_multi: {obj_uri}")
        assert "order_by" not in obj_uri.params
        assert "limit"    not in obj_uri.params
        if order_by != None:
            obj_uri.params["order_by"] = order_by
        obj_uri.params["limit"] = 100
        return self._dt_fetch_multi(str(obj_uri))



# =================================================================================================
# Backend for access to the datatracker via an offline archive:


class DTBackendArchive(DTBackend):
    def __init__(self, sqlite_file : str = "ietfdata.sqlite") -> None:
        super().__init__()
        self._ua += " (archive)"
        self._log.info(f"DTBackendArchive at {self._base_url}")
        assert sqlite3.threadsafety == 3
        self._db = sqlite3.connect(sqlite_file, check_same_thread=False)
        self._db.execute('PRAGMA synchronous = OFF;')
        self._db.execute('PRAGMA foreign_keys = ON;')



    def _fetch_schema(self, endpoint: str) -> Dict[str,Any]: 
        schema = self._dt_fetch(f"{endpoint}schema/")
        assert schema is not None

        result : Dict[str,Any] = {
            "endpoint"       : endpoint,
            "table"          : "ietf_dt" + endpoint.replace("/", "_")[7:-1],
            "sort_by"        : None,
            "columns"        : {}
        }
        if "ordering" in schema and schema["ordering"] is not None:
            result["sort_by"] = schema["ordering"][0]
        if "historical" in endpoint:
            result["sort_by"] = None
        for field_name in schema["fields"]:
            column = {}
            column["name"]     = field_name
            column["type"]     = schema["fields"][field_name]["type"]
            column["unique"]   = schema["fields"][field_name]["unique"]
            if column["type"] == "related":
                column["type"] = schema["fields"][field_name]["related_type"]
            result["columns"][field_name] = column
        return result



    def _fetch_schemas(self, endpoints:list[str]) -> None:
        self._db.execute("""CREATE TABLE IF NOT EXISTS ietf_dt_schema (
                                endpoint    TEXT PRIMARY KEY,
                                table_name  TEXT,
                                sort_by     TEXT) STRICT;""")

        self._db.execute("""CREATE TABLE IF NOT EXISTS ietf_dt_schema_columns (
                                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                                endpoint    TEXT NOT NULL,
                                column_name TEXT,
                                column_type TEXT,
                                FOREIGN KEY (endpoint) REFERENCES ietf_dt_schema (endpoint)) STRICT;""")

        self._db.execute("""CREATE INDEX IF NOT EXISTS index_ietf_dt_schema ON ietf_dt_schema (endpoint)""")
        self._db.execute("""CREATE INDEX IF NOT EXISTS index_ietf_dt_schema_columns ON ietf_dt_schema_columns (endpoint)""")

        for endpoint in endpoints:
            dbc = self._db.cursor()
            dbc.execute("SELECT COUNT(endpoint) FROM ietf_dt_schema WHERE endpoint = ?;", (endpoint, ))
            if int(dbc.fetchone()[0]) == 1:
                self._log.debug(f"_fetch_schemas: already got schema for {endpoint}")
                continue

            print(f"Fetch schema from datatracker: {endpoint}")

            schema = self._fetch_schema(endpoint)
            assert schema is not None

            sql1 = "INSERT INTO ietf_dt_schema VALUES (?, ?, ?);"
            val1 = (schema["endpoint"], schema["table"], schema["sort_by"])
            dbc.execute(sql1, val1)

            for column in schema["columns"].values():
                sql2 = "INSERT INTO ietf_dt_schema_columns VALUES (null, ?, ?, ?);"
                val2 = (schema["endpoint"], column["name"], column["type"])
                dbc.execute(sql2, val2)
            self._db.commit()



    def _create_tables(self, endpoints:list[str]) -> None:
        for endpoint in endpoints:
            dbc = self._db.cursor()
            sql = "SELECT table_name FROM ietf_dt_schema WHERE endpoint = ?;"
            val = (endpoint, )
            table_name = dbc.execute(sql, val).fetchone()[0]

            columns   = []
            subtables = {}

            sql = "SELECT column_name, column_type FROM ietf_dt_schema_columns WHERE endpoint = ?;"
            val = (endpoint, )
            schema_columns = dbc.execute(sql, val).fetchall()

            for column_name, column_type in schema_columns:
                if column_name == "resource_uri":
                    primary = " PRIMARY KEY"
                else:
                    primary = ""

                if column_type == "integer":
                    columns.append(f"   \"{column_name}\" INTEGER{primary}")
                elif column_type == "boolean":
                    columns.append(f"   \"{column_name}\" INTEGER{primary}")
                elif column_type == "string":
                    columns.append(f"   \"{column_name}\" TEXT{primary}")
                elif column_type == "date":
                    columns.append(f"   \"{column_name}\" TEXT{primary}")
                elif column_type == "datetime":
                    columns.append(f"   \"{column_name}\" TEXT{primary}")
                elif column_type == "timedelta":
                    columns.append(f"   \"{column_name}\" TEXT{primary}")
                elif column_type == "to_one":
                    columns.append(f"   \"{column_name}\" TEXT{primary}")
                elif column_type == "to_many":
                    subtable  = f"CREATE TABLE IF NOT EXISTS {table_name}_{column_name} (\n"
                    subtable += f"   \"id\" INTEGER PRIMARY KEY AUTOINCREMENT,\n"
                    subtable += f"   \"_parent\" TEXT,\n"
                    subtable += f"   \"{column_name}\" TEXT,\n"
                    subtable += f"   FOREIGN KEY (_parent) REFERENCES {table_name} (resource_uri)\n"
                    subtable += f") STRICT;"
                    subtables[f"{table_name}_{column_name}"] = subtable
                else:
                    print(f"ERROR: unknown column type: {column_type}")
                    sys.exit(1)

            self._log.debug(f"_create_tables: create table {table_name}")
            sql  = f"CREATE TABLE IF NOT EXISTS {table_name} (\n"
            sql += ",\n".join(columns)
            sql += f") STRICT"
            dbc.execute(sql, "")

            for table_name, subtable in subtables.items():
                self._log.debug(f"_create_tables: create table {table_name}")
                dbc.execute(subtable, "")
            self._db.commit()



    def _create_indexes(self, endpoints:dict[str,list[str]]) -> None:
        dbc = self._db.cursor()
        for endpoint, params in endpoints.items():
            sql = "SELECT table_name FROM ietf_dt_schema WHERE endpoint = ?;"
            val = (endpoint, )
            table_name = dbc.execute(sql, val).fetchone()[0]

            sql = "SELECT column_name, column_type FROM ietf_dt_schema_columns WHERE endpoint = ?;"
            val = (endpoint, )
            column_types = {}
            column_names = []
            for column_name, column_type in dbc.execute(sql, val).fetchall():
                column_names.append(column_name)
                column_types[column_name] = column_type

            index_columns = []
            for param in params:
                if param not in column_names:
                    raise RuntimeError(f"Unknown index column \"{param}\" for {table_name}")
                if column_types[param] == "to_many":
                    pass
                else:
                    index_columns.append(param)

            if   len(index_columns) == 0:
                continue
            elif len(index_columns) == 1:
                sql = f"CREATE INDEX IF NOT EXISTS index_{table_name} ON {table_name} ('{index_columns[0]}');"
                self._db.execute(sql)
            else:
                i = 0
                for length in range(1, len(index_columns)+1):
                    for arg in combinations(index_columns, length):
                        i += 1
                        s = ", ".join(map(lambda x: f"'{x}'", arg))
                        sql = f"CREATE INDEX IF NOT EXISTS index_{table_name}_{i} ON {table_name} ({s});"
                        self._db.execute(sql)
            self._db.commit()



    def _download_data(self, endpoints:list[str]) -> None:
        for endpoint in endpoints:
            dbc = self._db.cursor()
            sql = "SELECT table_name, sort_by FROM ietf_dt_schema WHERE endpoint = ?;"
            val = (endpoint, )
            table_name, sort_by = dbc.execute(sql, val).fetchone()

            dbc.execute(f"SELECT COUNT(*) FROM {table_name};", ())
            if int(dbc.fetchone()[0]) > 0:
                self._log.debug(f"_download_data: already downloaded {endpoint}")
                continue

            print(f"Fetch content from datatracker: {endpoint}")

            columns = []
            to_many = []
            to_one  = []
            sql = "SELECT column_name, column_type FROM ietf_dt_schema_columns WHERE endpoint = ?"
            val = (endpoint, )
            for column_name, column_type in dbc.execute(sql, val).fetchall():
                if column_type == "to_many":
                    to_many.append(column_name)
                elif column_type == "to_one":
                    to_one.append(column_name)
                    columns.append(column_name)
                else:
                    columns.append(column_name)

            if sort_by is None:
                self._log.debug(f"_download_data: not sorting {endpoint}")
                uri = f"{endpoint}?limit=100"
            else:
                if sort_by in columns or sort_by in to_many:
                    self._log.debug(f"_download_data: sorting {endpoint} by {sort_by}")
                    uri = f"{endpoint}?limit=100&order_by={sort_by}"
                else:
                    self._log.debug(f"_download_data: not sorting {endpoint} - {sort_by} is not a column")
                    uri = f"{endpoint}?limit=100"
            self._log.debug(f"_download_data: download {uri}")

            for item in self._dt_fetch_multi(uri):
                placeholders = ",".join(["?"] * len(columns))
                # The following should be INSERT INTO, but the datatracker occasionally
                # returns duplicate values so we use INSERT OR REPLACE INTO instead, to
                # avoid "UNIQUE constraint failed" errors from sqlite.
                col_sql = f"INSERT OR REPLACE INTO {table_name} VALUES ({placeholders});"
                col_val = []
                for column in columns:
                    if column in to_one:
                        if isinstance(item[column], str):
                            assert item[column].startswith("/api/v1/") or item[column] == ""
                        elif isinstance(item[column], dict):
                            # Fields with type to_one are supposed to contain URIs that point
                            # to other items in the database. In some places, the datatracker
                            # is misconfigured and returns the referenced item inline. Convert
                            # such results to strings, so they can be stored in sqlite.
                            item[column] = str(item[column])
                            self._log.debug(f"_download_data: converted to_one dict to string: {item[column]}")
                        elif item[column] is None:
                            pass
                        else:
                            raise RuntimeError(f"Unexpected type for to_one field: {item[column]}")
                    col_val.append(item[column])
                dbc.execute(col_sql, col_val)

                for column in to_many:
                    for subitem in item[column]:
                        if isinstance(subitem, dict):
                            subitem = json.dumps(subitem)
                        sub_sql = f"INSERT INTO {table_name}_{column} VALUES (null, ?, ?);"
                        sub_val = (item["resource_uri"], subitem)
                        dbc.execute(sub_sql, sub_val)
                self._db.commit()



    def update(self) -> None:
        endpoints = {
            "/api/v1/doc/ballotdocevent/" : ["ballot_type", "by", "doc", "type"],
            "/api/v1/doc/ballottype/" : [],
            "/api/v1/doc/docevent/" : ["doc", "by", "type"],
            "/api/v1/doc/document/" : ["type", "states", "stream", "group"],
            "/api/v1/doc/documentauthor/" : ["person", "document", "email"],
            "/api/v1/doc/documenturl/" : ["doc"],
            "/api/v1/doc/relateddocument/" : ["source", "target", "relationship"],
            "/api/v1/doc/state/" : ["type", "slug"],
            "/api/v1/doc/statetype/" : [],
            "/api/v1/group/changestategroupevent/" : ["by", "group", "state"],
            "/api/v1/group/group/" : ["acronym", "name", "state", "parent"],
            "/api/v1/group/groupevent/" : ["by", "group", "type"],
            "/api/v1/group/grouphistory/" : ["acronym", "name", "state", "parent"],
            "/api/v1/group/groupmilestone/" : ["group", "state"],
            "/api/v1/group/groupmilestonehistory/" : ["group", "milestone", "state"],
            "/api/v1/group/groupurl/" : ["group"],
            "/api/v1/group/milestonegroupevent/" : ["by", "group", "milestone", "type"],
            "/api/v1/group/role/" : ["email", "group", "name", "person"],
            "/api/v1/group/rolehistory/" : ["email", "group", "name", "person"],
            "/api/v1/ipr/genericiprdisclosure/" : ["holder_legal_name", "holder_contact_name", "submitter_email", "submitter_name", "time"],
            "/api/v1/ipr/holderiprdisclosure/" : ["holder_legal_name", "holder_contact_name", "ietfer_name", "ietfer_contact_email", "licensing", "submitter_email", "submitter_name", "time"],
            "/api/v1/ipr/iprdisclosurebase/" : ["holder_legal_name", "state", "submitter_email", "submitter_name", "time"],
            "/api/v1/ipr/thirdpartyiprdisclosure/" : ["holder_legal_name", "ietfer_contact_email", "ietfer_name", "submitter_email", "submitter_name", "time"],
            "/api/v1/meeting/attended/" : ["session", "person"],
            "/api/v1/meeting/meeting/" : ["date", "type"],
            "/api/v1/meeting/registration/" : ["affiliation", "country_code", "email", "first_name", "last_name", "meeting", "person"],
            "/api/v1/meeting/schedtimesessassignment/" : ["schedule"],
            "/api/v1/meeting/schedule/" : [],
            "/api/v1/meeting/schedulingevent/" : ["session", "by"],
            "/api/v1/meeting/session/" : ["meeting", "group"],
            "/api/v1/meeting/timeslot/" : [],
            "/api/v1/name/ballotpositionname/" : ["slug"],
            "/api/v1/name/continentname/" : [],
            "/api/v1/name/countryname/" : ["continent", "in_eu", "slug", "name"],
            "/api/v1/name/docrelationshipname/" : [],
            "/api/v1/name/doctagname/" : [],
            "/api/v1/name/doctypename/" : [],
            "/api/v1/name/docurltagname/" : [],
            "/api/v1/name/extresourcename/" : [],
            "/api/v1/name/extresourcetypename/" : [],
            "/api/v1/name/groupmilestonestatename/" : [],
            "/api/v1/name/groupstatename/" : [],
            "/api/v1/name/grouptypename/" : [],
            "/api/v1/name/iprdisclosurestatename/" : [],
            "/api/v1/name/iprlicensetypename/" : [],
            "/api/v1/name/meetingtypename/" : [],
            "/api/v1/name/reviewassignmentstatename/" : [],
            "/api/v1/name/reviewrequeststatename/" : [],
            "/api/v1/name/reviewresultname/" : [],
            "/api/v1/name/reviewtypename/" : [],
            "/api/v1/name/rolename/" : [],
            "/api/v1/name/sessionpurposename/" : [],
            "/api/v1/name/sessionstatusname/" : [],
            "/api/v1/name/streamname/" : ["slug"],
            "/api/v1/person/alias/" : ["person", "name"],
            "/api/v1/person/email/" : ["person", "address"],
            "/api/v1/person/historicalemail/" : ["person", "address"],
            "/api/v1/person/historicalperson/" : ["id"],
            "/api/v1/person/person/" : ["name", "ascii", "plain"],
            "/api/v1/person/personextresource/" : ["person", "name"],
            "/api/v1/review/historicalreviewassignment/" : ["assigned_on", "completed_on", "result", "review_request", "reviewer", "state"],
            "/api/v1/review/historicalreviewersettings/" : ["person", "team"],
            "/api/v1/review/historicalreviewrequest/" : ["doc", "requested_by", "state", "team", "type"],
            "/api/v1/review/historicalunavailableperiod/" : ["history_type", "id", "person", "team"],
            "/api/v1/review/nextreviewerinteam/" : ["team"],
            "/api/v1/review/reviewassignment/" : ["assigned_on", "completed_on", "result", "review_request", "reviewer", "state"],
            "/api/v1/review/reviewersettings/" : ["person", "team"],
            "/api/v1/review/reviewrequest/" : ["doc", "requested_by", "state", "team", "type"],
            "/api/v1/review/reviewsecretarysettings/" : ["person", "team"],
            "/api/v1/review/reviewteamsettings/" : ["group"],
            "/api/v1/review/reviewwish/" : ["doc", "person", "team"],
            "/api/v1/review/unavailableperiod/" : ["person", "team"],
            "/api/v1/stats/countryalias/" : ["alias"],
            "/api/v1/stats/meetingregistration/" : ["affiliation", "country_code", "email", "first_name", "last_name", "meeting", "person"],
            "/api/v1/submit/submission/" : ["submission_date"],
            "/api/v1/submit/submissioncheck/" : [],
            "/api/v1/submit/submissionevent/" : ["submission"]
        }

        api_endpoints = list(endpoints.keys())

        self._fetch_schemas(api_endpoints)
        self._create_tables(api_endpoints)
        self._create_indexes(endpoints)
        self._download_data(api_endpoints)



    def datatracker_get_single(self, obj_uri: URI) -> Optional[Dict[str, Any]]:
        assert obj_uri.uri is not None
        assert obj_uri.params == {}

        # Find the endpoint to fetch:
        endpoint = f"{"/".join(obj_uri.uri.split("/")[:5])}/"

        self._log.debug(f"datatracker_get_single: {endpoint}")

        # Find the table from which it will be fetched:
        dbc = self._db.cursor()
        sql = "SELECT table_name FROM ietf_dt_schema WHERE endpoint = ?;"
        val = (endpoint, )
        res = dbc.execute(sql, val).fetchone()
        if res is None:
            self._log.warn(f"datatracket_get_single: cannot find database table for {endpoint}")
            return None
        table_name = res[0]

        # Find the colums to extract and whether single or to_many
        columns = []
        to_one  = []
        to_many = []
        sql = "SELECT column_name, column_type FROM ietf_dt_schema_columns WHERE endpoint = ?"
        for column_name, column_type in dbc.execute(sql, (endpoint, )).fetchall():
            if column_type == "to_many":
                to_many.append(column_name)
            else:
                columns.append(column_name)
                if column_type == "to_one":
                    to_one.append(column_name)

        # Reconstruct single value fields in JSON
        result = {}
        sql    = f"SELECT "
        sql   += ", ".join(map(lambda x : f"\"{x}\"", columns))
        sql   += f" FROM {table_name} WHERE resource_uri = ?;"
        #qplan = dbc.execute("EXPLAIN QUERY PLAN " + sql, (obj_uri.uri, )).fetchone()
        #print(qplan)
        res1   = dbc.execute(sql, (obj_uri.uri, )).fetchone()
        if res1 is None:
            self._log.debug(f"datatracker_get_single: cannot find {obj_uri.uri} in database")
            return None
        for column_name, column_val in zip(columns, res1):
            result[column_name] = column_val

        # Reconstruct to_many fields in JSON
        for column in to_many:
            # Ensure an appropriate index exists before executing the query
            index_sql = f"CREATE INDEX IF NOT EXISTS index_{table_name}_{column} ON {table_name}_{column} (_parent)"
            self._db.execute(index_sql)

            result[column] = []
            sql = f"SELECT {column} FROM {table_name}_{column} WHERE _parent = ?;"
            #qplan = dbc.execute("EXPLAIN QUERY PLAN " + sql, (obj_uri.uri, )).fetchone()
            #print(qplan)
            for res2 in dbc.execute(sql, (obj_uri.uri, )).fetchall():
                result[column].append(res2[0])

        return result



    def datatracker_get_multi(self, obj_uri: URI, order_by: Optional[str] = None) -> Iterator[Dict[Any, Any]]:
        assert obj_uri.uri is not None

        # Find the endpoint from which to fetch items:
        endpoint = obj_uri.uri

        self._log.debug(f"_datatracker_get_multi: {obj_uri} order_by={order_by}")

        # Find the table from which they will be fetched:
        dbc = self._db.cursor()
        sql = "SELECT table_name FROM ietf_dt_schema WHERE endpoint = ?;"
        val = (endpoint, )
        table_name = dbc.execute(sql, val).fetchone()[0]

        # Find the colums to extract and whether they are single or to_many:
        columns = []
        to_one  = []
        to_many = []
        sql = "SELECT column_name, column_type FROM ietf_dt_schema_columns WHERE endpoint = ?"
        for column_name, column_type in dbc.execute(sql, (endpoint, )).fetchall():
            if column_type == "to_many":
                to_many.append(column_name)
            elif column_type == "to_one":
                to_one.append(column_name)
            else:
                columns.append(column_name)

        # Build the SQL query to select the items from the endpoint:
        sql  = f"SELECT "
        sql += ", ".join(map(lambda x : f"\"{x}\"", columns + to_one))
        sql += f" FROM {table_name}"
        index_names  = []
        param_names  = []
        param_values = []
        if len(obj_uri.params) > 0:
            sql += f" WHERE "
            for param_name, param_value in obj_uri.params.items():
                if param_name in columns:
                    index_names.append(f"\"{param_name}\"")
                    param_names.append(f"\"{param_name}\" = ?")
                    param_values.append(param_value)
                elif param_name.endswith("__contains") and param_name[:-10] in columns:
                    index_names.append(f"\"{param_name[:-10]}\"")
                    param_names.append(f"\"{param_name[:-10]}\" LIKE ?")
                    param_values.append(f"%{param_value}%")
                elif param_name.endswith("__gt") and param_name[:-4] in columns:
                    index_names.append(f"\"{param_name[:-4]}\"")
                    param_names.append(f"\"{param_name[:-4]}\" > ?")
                    param_values.append(param_value)
                elif param_name.endswith("__gte") and param_name[:-5] in columns:
                    index_names.append(f"\"{param_name[:-5]}\"")
                    param_names.append(f"\"{param_name[:-5]}\" >= ?")
                    param_values.append(param_value)
                elif param_name.endswith("__lt") and param_name[:-4] in columns:
                    index_names.append(f"\"{param_name[:-4]}\"")
                    param_names.append(f"\"{param_name[:-4]}\" < ?")
                    param_values.append(param_value)
                elif param_name.endswith("__lte") and param_name[:-5] in columns:
                    index_names.append(f"\"{param_name[:-5]}\"")
                    param_names.append(f"\"{param_name[:-5]}\" <= ?")
                    param_values.append(param_value)
                elif param_name in to_one:
                    index_names.append(f"\"{param_name}\"")
                    # Several datatracker API endpoints allow querying documents, but
                    # take a document ID rather than a document name as their parameter.
                    # The value returned by the datatracker, that we store in the sqlite
                    # database, is however the document name. We use params_alt to allow
                    # DataTracker() class to pass in both the document ID and name.
                    if param_name in obj_uri.params_alt:
                        param_names.append(f"\"{param_name}\" = ?")
                        param_values.append(obj_uri.params_alt[param_name])
                    else:
                        # FIXME: the use of LIKE forces sqlite to scan rather than use the index
                        param_names.append(f"\"{param_name}\" LIKE ?")
                        param_values.append(f"/api/v1/%/{param_value}/")
                elif param_name in to_many:
                    raise RuntimeError(f"_datatracker_get_multi on {obj_uri} to_many parameter \"{param_name}\" not implmemented")
                else:
                    raise RuntimeError(f"_datatracker_get_multi on {obj_uri} unknown parameter \"{param_name}\"")
            sql += " AND ".join(param_names)
        if order_by is not None:
            sql += f" ORDER BY {order_by}"
        sql += ";"

        # Ensure an appropriate index exists before executing the query
        #if len(index_names) > 0:
        #    index_sql = f"CREATE INDEX IF NOT EXISTS index_{table_name} ON {table_name} ({", ".join(index_names)});"
        #    self._log.debug(index_sql)
        #    self._db.execute(index_sql)

        #print(sql)
        #print(param_values)
        qplan = dbc.execute("EXPLAIN QUERY PLAN " + sql, param_values).fetchone()
        if len(qplan) == 4:
            if not qplan[3].startswith("SEARCH"):
                if "LIKE ?" in sql:
                    # LIKE queries always SCAN
                    pass 
                elif len(param_values) == 0:
                    # If there are no parameters we're pulling everything, so a SCAN is expected
                    pass
                else:
                    raise RuntimeError(f"No index for {qplan} for {sql} {param_values}")

        # Reconstruct the JSON object
        for items in dbc.execute(sql, param_values).fetchall():
            result = {}
            for column_name, column_val in zip(columns + to_one, items):
                result[column_name] = column_val
            for column in to_many:
                result[column] = []
                sql = f"SELECT {column} FROM {table_name}_{column} WHERE _parent = ?;"
                for res2 in dbc.execute(sql, (result["resource_uri"], )).fetchall():
                    result[column].append(res2[0])
            yield result

