import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Depends, status, HTTPException, Response, Request
from utils.collector_ends import main_util_collector_program_names
from utils.received_data import extract_parts_info, log_raw_request, log_received_data
from utils.lighting_linked_serial import main_lighting_linked_serials
from utils.check_bin import process_single_msn
from utils.batery import main_util_batery_check
from utils.blocking_machine import get_assembly_form, get_counted_fails, get_counter, increment_or_create_counter, pass_password
from utils.get_last_goldens import get_last_goldens_check, get_goldens_for_test
from datetime import datetime

from collections import defaultdict

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from pymysql.cursors import DictCursor

from aidon_utils.get_pallet_info_spea import get_sns_from_pallets

from models import BateryCheckRequest, UnlockRequest
from typing import List, Optional, Tuple, Literal, Dict
from database import CONNECTION_STRING, CONNECTION_STRING_LOCAL_POSTGRES, MYSQL_DATABASES, MYSQL_CONFIG
from pyodbc import connect
import pymysql

from pydantic import BaseModel, Field
import asyncio
import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
import re

pools = {}
scheduler = AsyncIOScheduler()

logger = logging.getLogger(__name__)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

def run_aoi_sync_job():
    try:
        pool = pools.get("postgres")
        if not pool:
            logger.warning("Pula połączeń Postgres nie jest jeszcze gotowa.")
            return

        with pool.connection() as pg_conn:
            pg_conn.row_factory = dict_row
            process_all_aoi_databases(pg_conn=pg_conn)

    except Exception as e:
        logger.error("Błąd podczas cyklicznej synchronizacji AOI: %s", e, exc_info=True)


async def aoi_sync_task():
    await asyncio.to_thread(run_aoi_sync_job)


@asynccontextmanager
async def lifespan(app: FastAPI):
    pools["postgres"] = ConnectionPool(
        conninfo=CONNECTION_STRING_LOCAL_POSTGRES,
        min_size=2,
        max_size=10,
        open=True
    )

    scheduler.add_job(
        aoi_sync_task,
        trigger="interval",
        seconds=2,
        id="aoi_sync_job",
        replace_existing=True,
        max_instances=1,
    )
    scheduler.start()
    logger.info("Scheduler AOI uruchomiony (interwał: 5s).")

    yield

    scheduler.shutdown(wait=False)
    pools["postgres"].close()
    logger.info("Scheduler i pule bazodanowe zostały zamknięte.")


app = FastAPI(lifespan=lifespan)

def get_db():
    with pools["postgres"].connection() as conn:
        conn.row_factory = dict_row
        yield conn


@app.get('/mes/health-check/')
async def health_check():
    return {"message": "I'm okay, thanks :)"}


@app.get('/mes/get-collector/{id}/')
async def collector_program_names(id: int):
    data = main_util_collector_program_names(id)
    return data


@app.get('/mes/lighting_linked_serial/{id}/')
async def lighting_linked_serial_func(id: str):
    data = main_lighting_linked_serials(id)
    return data


@app.post('/mes/check_bins/')
async def bin_list_checker(requests: List[str]):
    final_result = {}
    
    with connect(CONNECTION_STRING) as conn:
        cursor = conn.cursor()
        for sn in requests:
            final_result[sn] = process_single_msn(cursor, sn)
            
    return final_result


@app.post('/mes/check-batery/')
async def check_batery(request_data: BateryCheckRequest):
    serial_number = request_data.sn

    data = main_util_batery_check(serial_number)
    return data


@app.post('/mes/aidon-boxing/receive-data/')
async def receive_data(request: Request):
    """Przyjmuje dowolny JSON, wyciąga idParts i msn i zapisuje je do osobnego pliku logu."""
    await log_raw_request(request)  # debug: przed parsowaniem, żeby złapać też błędne body

    try:
        body = await request.json()
    except ValueError:
        logger.warning("receive-data: body nie jest poprawnym JSON-em")
        return {"status": "ignored", "reason": "body is not valid JSON"}

    id_parts, msn = extract_parts_info(body)

    missing = [name for name, value in (("idParts", id_parts), ("msn", msn)) if value is None]
    if missing:
        logger.warning("receive-data: brak pól %s w body", missing)
        return {"status": "ignored", "reason": "missing fields", "missing": missing}

    log_received_data(id_parts, msn)
    return {"status": "logged", "idParts": id_parts, "msn": msn}


@app.get('/mes/machine-block-info/')
def get_machine_block_info(phase_id: int, internal_code: int, conn: psycopg.Connection = Depends(get_db)):

    with conn.cursor() as cursor:
        counter = get_counter(cursor, phase_id)
        if counter <= 200:
            increment_or_create_counter(cursor, phase_id)
        else: counter = 200

    with connect(CONNECTION_STRING) as conn:
        cur = conn.cursor()
        data = get_counted_fails(cur, counter, phase_id, internal_code)
    
    if not data:
        return {"success": "Mozna produkowac", "status": "can_produce", "message": ""}
    
    if data[1] >= 3:
        return {"error": "Mamy ponad 3 błędy tego samego typu należy wpisac hasło", "status": "pass_password", "message": f"{data[0]}"}

    return {"success": "Mozna produkowac", "status": "can_produce", "message": ""}


@app.post('/mes/unlock/')
def unlock_machine(data: UnlockRequest, conn: psycopg.Connection = Depends(get_db)):
    with conn.cursor() as cursor:
        success = pass_password(cursor, data.phase_id, data.internal_code, data.password_attempt)
        
    if not success:
        return {"status": "error", "message": "Błędne hasło!"}
        
    return {"status": "success", "message": "Licznik zresetowany, odblokowano."}


class PalletInRequest(BaseModel):
    pallet: str


class SnSRequest(BaseModel):
    sn: str
    result: str

class PalletOutRequest(BaseModel):
    pallet: str
    items: List[SnSRequest]


class FVTPalletRequest(BaseModel):
    pallet_number: str = Field(..., example="15028383-15028383-01")


class FVTItemDetail(BaseModel):
    place_num: int = Field(..., ge=1, example=1)
    previous_station_result: Literal["PASS", "FAIL"] = Field(..., example="PASS")


class FVTPalletResponse(BaseModel):
    pallet_number: str = Field(..., example="15028383-15028383-01")
    items: Dict[str, FVTItemDetail]

class HTTPError(BaseModel):
    detail: str

def mark_pallet_as_used(cur: psycopg.Cursor, pallet_id: int) -> None:
    cur.execute(
        """
        UPDATE aidon_palletfullinfo
        SET full_used = TRUE
        WHERE id = %s AND full_used = FALSE
        RETURNING id
        """,
        (pallet_id,),
    )

    if cur.fetchone() is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Pallet {pallet_id} was already marked as used",
        )

def process_pallet_check_in(pallet: str, conn: psycopg.Connection, mark_used: bool = False) -> dict:
    with conn.cursor(row_factory=dict_row) as cursor:
        data = get_sns_from_pallets(cursor, pallet)

        if not data:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Active pallet not found: {pallet}"
            )

        first_row = data[0]
        result = {
            "pallet_number": pallet,
            "pallet_id": first_row["pallet_id"],
            "db_board_id": first_row["db_board_id"],
            "boards": [
                {"sn": row["sn"], "place_num": row["place_num"]}
                for row in data if row.get("sn") is not None
            ],
        }

        if mark_used:
            mark_pallet_as_used(cursor, first_row["pallet_id"])

    if mark_used:
        conn.commit()

    return result


@app.post("/mes/aidon/ict/pallet/in/")
def aidon_spea_pallet_check_in(payload: PalletInRequest, conn: psycopg.Connection = Depends(get_db)):
    return process_pallet_check_in(payload.pallet, conn)


@app.post("/mes/aidon/fct/application/pallet/")
def aidon_fct_application_pallet(payload: PalletInRequest, conn: psycopg.Connection = Depends(get_db)):
    return process_pallet_check_in(payload.pallet, conn, mark_used=True)


def normalize_and_validate_items(items: List[SnSRequest]) -> List[Tuple[str, bool]]:
    normalized = []
    for item in items:
        res = item.result.strip().upper()
        if res not in ("PASS", "FAIL"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "STATUS": "ERROR",
                    "MESSAGE": f"INVALID RESULT '{item.result}' FOR SN {item.sn}. MUST BE PASS OR FAIL"
                }
            )
        normalized.append((item.sn, res == "PASS"))
    return normalized


def get_active_pallet_id(cur: psycopg.Cursor, pallet_number: str) -> Optional[int]:
    cur.execute(
        """
        SELECT id 
        FROM aidon_palletfullinfo 
        WHERE pallet_number = %s AND full_used = FALSE 
        ORDER BY created_at DESC 
        LIMIT 1
        """,
        (pallet_number,)
    )
    row = cur.fetchone()
    if not row:
        return None
    
    return row["id"] if isinstance(row, dict) else row[0]


def update_pallet_sn_results(cur: psycopg.Cursor, pallet_id: int, items_data: List[Tuple[str, bool]]) -> None:
    cur.executemany(
        """
        UPDATE aidon_sntoboard AS sb
        SET 
            ict_result = val.new_res,
            full_result = CASE 
                WHEN sb.full_result IS FALSE THEN FALSE
                ELSE val.new_res
            END
        FROM (VALUES (%s, %s::boolean)) AS val(sn, new_res)
        WHERE sb.pallet_id = %s AND sb.sn = val.sn
        """,
        [(sn, res, pallet_id) for sn, res in items_data]
    )


@app.post("/mes/aidon/ict/pallet/out/")
def aidon_spea_pallet_check_in(payload: PalletOutRequest, conn: psycopg.Connection = Depends(get_db)):
    pallet_num = payload.pallet.strip().upper()

    if not payload.items:
        return {
            "STATUS": "SUCCESS",
            "MESSAGE": f"NO ITEMS TO PROCESS FOR PALLET {pallet_num}"
        }

    items_to_update = normalize_and_validate_items(payload.items)

    with conn.cursor() as cur:
        pallet_id = get_active_pallet_id(cur, pallet_num)
        
        if pallet_id is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={
                    "STATUS": "ERROR",
                    "MESSAGE": f"ACTIVE PALLET {pallet_num} NOT FOUND"
                }
            )

        update_pallet_sn_results(cur, pallet_id, items_to_update)
        conn.commit()

    return {"success": f"success, {pallet_num}"}


@app.post("/mes/aidon/fct/metrology/pallet/")
def aidon_fct_metrology_pallet_check(payload: FVTPalletRequest, conn: psycopg.Connection = Depends(get_db)):
    pallet_num = payload.pallet_number.strip().upper()

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, pallet_number 
            FROM aidon_palletfullinfo 
            WHERE UPPER(pallet_number) = %s AND full_used = FALSE 
            ORDER BY created_at DESC 
            LIMIT 1
            FOR UPDATE
            """,
            (pallet_num,),
        )
        pallet_row = cur.fetchone()

        if not pallet_row:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Active pallet not found (full_used=False): {payload.pallet_number}",
            )

        pallet_id = pallet_row["id"] if isinstance(pallet_row, dict) else pallet_row[0]

        cur.execute(
            """
            SELECT sn, place_num, full_result 
            FROM aidon_sntoboard 
            WHERE pallet_id = %s AND sn IS NOT NULL
            ORDER BY place_num ASC
            """,
            (pallet_id,),
        )
        rows = cur.fetchall()

        items_dict = {}
        for row in rows:
            prev_result = "PASS" if row["full_result"] is True else "FAIL"
            items_dict[row["sn"]] = FVTItemDetail(
                place_num=row["place_num"],
                previous_station_result=prev_result,
            )

        mark_pallet_as_used(cur, pallet_id)

    conn.commit()

    return FVTPalletResponse(pallet_number=payload.pallet_number, items=items_dict)


def close_previous_active_pallets(cur: psycopg.Cursor, pallet_number: str, db_board_id: int) -> int:
    cur.execute(
        """
        UPDATE aidon_palletfullinfo
        SET full_used = TRUE
        WHERE UPPER(pallet_number) = UPPER(%s)
          AND full_used = FALSE
          AND db_board_id < %s
        """,
        (pallet_number, db_board_id),
    )
    return cur.rowcount


def create_new_pallet(pg_conn: psycopg.Connection, records: list[dict], product: str, db_name: str | None = None) -> int:
    if not records:
        return 0

    grouped_boards = defaultdict(list)
    for row in records:
        grouped_boards[row["dbboardid"]].append(row)

    inserted_pallets_count = 0

    with pg_conn.cursor() as cur:
        for db_board_id, board_records in sorted(grouped_boards.items(), key=lambda kv: int(kv[0])):
            pallet_row_data = next(
                (r for r in board_records if int(r.get("subboardid", -1)) == 0),
                None
            )

            if not pallet_row_data or not pallet_row_data.get("barcode"):
                logger.warning(
                    "[%s] Brak wpisu palety (subboardid=0) dla dbboardid=%s. Pomijam.",
                    product,
                    db_board_id
                )
                continue

            pallet_number = pallet_row_data["barcode"].strip()

            closed = close_previous_active_pallets(cur, pallet_number, db_board_id)
            if closed:
                logger.info(
                    "[%s] Zamknięto %d starszych aktywnych palet o numerze %s (nowy dbboardid=%s).",
                    product, closed, pallet_number, db_board_id
                )

            cur.execute(
                """
                INSERT INTO aidon_palletfullinfo (
                    db_board_id,
                    pallet_number,
                    product,
                    full_used,
                    created_at
                )
                VALUES (%s, %s, %s, FALSE, NOW())
                ON CONFLICT (product, db_board_id, pallet_number) 
                DO UPDATE SET product = EXCLUDED.product
                RETURNING id;
                """,
                (db_board_id, pallet_number, product),
            )
            pallet_row = cur.fetchone()
            pallet_id = pallet_row["id"] if isinstance(pallet_row, dict) else pallet_row[0]

            sorted_boards = sorted(board_records, key=lambda x: int(x.get("subboardid", 0)))
            sn_entries = []

            for row in sorted_boards:
                sub_id = int(row.get("subboardid", 0))
                barcode = row.get("barcode")

                if sub_id > 0 and barcode and barcode.strip():
                    aoi_pass = aoi_result_is_pass(row)

                    sn_entries.append((
                        pallet_id,
                        barcode.strip(),
                        sub_id,
                        aoi_pass,
                        None,
                        None,
                        aoi_pass
                    ))

            if sn_entries:
                cur.executemany(
                    """
                    INSERT INTO aidon_sntoboard (
                        pallet_id,
                        sn,
                        place_num,
                        aoi_result,
                        ict_result,
                        fvt_result,
                        full_result
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT DO NOTHING;
                    """,
                    sn_entries,
                )

            inserted_pallets_count += 1

        pg_conn.commit()

    logger.info("[%s] Utworzono %d nowych palet z powiązanymi SN.", product, inserted_pallets_count)
    return inserted_pallets_count

def get_latest_db_board_id_for_product(cur: psycopg.Cursor, product_host: str) -> int:
    cur.execute("SELECT COALESCE(MAX(db_board_id), 0) AS max_id FROM aidon_palletfullinfo WHERE product = %s;", (product_host,))
    row = cur.fetchone()
    return row["max_id"] if isinstance(row, dict) else row[0]


def fetch_aoi_records(cursor, last_db_board_id: int, limit: int = 500, newest_first: bool = False) -> list[dict]:
    """
    Pobiera dane AOI w formacie wierszy (dbboardid, subboardid, barcode, testtime, reportresult, confirmresult):
      - subboardid = 0  -> paleta (t_barcodes, wynik całej płyty z t_boards)
      - subboardid > 0  -> SN z własnym wynikiem z t_subboards (confirmresult jest najważniejszy)
    1 = fail, 0 = pass.
    """
    order = "DESC" if newest_first else "ASC"
    cursor.execute(
        f"""
        SELECT b.dbboardid, b.testtime, b.reportresult, b.confirmresult, bc.barcode
        FROM aoidatav4.t_barcodes bc
        JOIN aoidatav4.t_boards b ON bc.dbboardid = b.dbboardid
            AND bc.subboardid = '0'
        WHERE b.dbboardid > %s
        ORDER BY b.dbboardid {order}
        LIMIT %s;
        """,
        (last_db_board_id, limit),
    )
    pallets = cursor.fetchall()
    if not pallets:
        return []

    board_ids = [p["dbboardid"] for p in pallets]
    placeholders = ",".join(["%s"] * len(board_ids))
    cursor.execute(
        f"""
        SELECT dbboardid, subboardid, barcode, testtime, reportresult, confirmresult
        FROM aoidatav4.t_subboards
        WHERE dbboardid IN ({placeholders})
        ORDER BY dbboardid {order}, subboardid ASC;
        """,
        board_ids,
    )
    subs_by_board = defaultdict(list)
    for s in cursor.fetchall():
        subs_by_board[s["dbboardid"]].append(s)

    records = []
    for p in pallets:
        records.append({
            "dbboardid": p["dbboardid"],
            "subboardid": 0,
            "barcode": p["barcode"],
            "testtime": p["testtime"],
            "reportresult": p["reportresult"],
            "confirmresult": p["confirmresult"],
        })
        records.extend(subs_by_board.get(p["dbboardid"], []))
    return records


def aoi_result_is_pass(row: dict) -> bool:
    final_res = row.get("confirmresult")
    if final_res is None:
        final_res = row.get("reportresult")
    return final_res == 0 if final_res is not None else False


def process_single_database(pg_conn: psycopg.Connection, db_key: str, db_config: dict, last_db_board_id: int):
    host_identifier = db_config.get("host", db_key)

    try:
        with pymysql.connect(**db_config, cursorclass=DictCursor) as conn:
            with conn.cursor() as cursor:
                records = fetch_aoi_records(cursor, last_db_board_id)

            if not records:
                logger.info("[%s] Brak nowych wpisów (dbboardid > %s).", host_identifier, last_db_board_id)
                return {"database": db_key, "product": host_identifier, "status": "no_new_data", "count": 0}

            logger.info("[%s] Pobrano %d wierszy z AOI. Rozpoczynam zapis...", host_identifier, len(records))
            created_count = create_new_pallet(pg_conn=pg_conn, records=records, product=host_identifier, db_name=db_key)

            return {
                "database": db_key,
                "product": host_identifier,
                "status": "processed",
                "records_fetched": len(records),
                "pallets_created": created_count,
                "last_processed_id": records[-1]["dbboardid"]
            }

    except pymysql.MySQLError as e:
        logger.error("[%s] Błąd MySQL: %s", host_identifier, e)
        return {"database": db_key, "product": host_identifier, "status": "error", "error": str(e)}


def process_all_aoi_databases(pg_conn: psycopg.Connection):
    results = []
    for db_key, config in MYSQL_DATABASES.items():
        product_host = config.get("host", db_key)

        with pg_conn.cursor() as cur:
            last_id = get_latest_db_board_id_for_product(cur, product_host)

        logger.info("[%s] Synchronizacja AOI od id > %d", product_host, last_id)
        results.append(process_single_database(
            pg_conn=pg_conn, db_key=db_key, db_config=config, last_db_board_id=last_id
        ))

    return results


@app.post("/mes/aidon/aoi/sync/")
def sync_aoi_pallets(conn: psycopg.Connection = Depends(get_db)):
    return {"status": "completed", "details": process_all_aoi_databases(pg_conn=conn)}


@app.post("/mes/aidon/aoi/")
def get_recent_aoi_boards():
    query = """
        SELECT 
            bc.dbboardid, 
            bc.subboardid, 
            bc.barcode, 
            b.testtime, 
            b.reportresult, 
            b.confirmresult 
        FROM aoidatav4.t_barcodes bc 
        JOIN aoidatav4.t_boards b ON bc.dbboardid = b.dbboardid
        ORDER BY b.dbboardid DESC
        LIMIT 20;
    """

    with pymysql.connect(**MYSQL_CONFIG) as conn:
        with conn.cursor() as cursor:
            cursor.execute(query)
            records = cursor.fetchall()

    return {"count": len(records), "data": records}


@app.get("/mes/aidon/aoi/v2/")
def get_recent_aoi_boards_v2(limit: int = 20, db: str = "aoi_metrology_aidon", after_id: int = 0):
    """Podgląd danych AOI w nowym formacie (tylko odczyt, bez zapisu do Postgresa)."""
    db_config = MYSQL_DATABASES.get(db)
    if not db_config:
        raise HTTPException(status_code=400, detail=f"Nieznana baza '{db}'. Dostępne: {list(MYSQL_DATABASES)}")
    limit = max(1, min(limit, 500))

    with pymysql.connect(**db_config, cursorclass=DictCursor) as conn:
        with conn.cursor() as cursor:
            records = fetch_aoi_records(cursor, after_id, limit=limit, newest_first=True)

    pallets: dict[int, dict] = {}
    for row in records:
        if int(row["subboardid"]) == 0:
            pallets[row["dbboardid"]] = {
                "dbboardid": row["dbboardid"],
                "pallet_number": (row["barcode"] or "").strip(),
                "testtime": row["testtime"],
                "reportresult": row["reportresult"],
                "confirmresult": row["confirmresult"],
                "aoi_pass": aoi_result_is_pass(row),
                "boards": [],
            }
        elif row["dbboardid"] in pallets:
            pallets[row["dbboardid"]]["boards"].append({
                "place_num": int(row["subboardid"]),
                "sn": (row["barcode"] or "").strip(),
                "reportresult": row["reportresult"],
                "confirmresult": row["confirmresult"],
                "aoi_pass": aoi_result_is_pass(row),
            })

    data = list(pallets.values())
    return {"count": len(data), "data": data}


def extract_machine_id_from_details(details: str) -> Optional[str]:
    if not details:
        return None
    match = re.search(r"\\+([^\\]+)\\+", details)
    return match.group(1).strip() if match else None


def get_standalone_golden_info(goldens_map: dict[str, dict], machine_id: str) -> Optional[dict]:
    clean_target = machine_id.strip().upper()
    pattern = re.compile(r"STANDALONE\s*-\s*\[([A-Za-z0-9_-]+)\]", re.IGNORECASE)

    for sn, info in goldens_map.items():
        details = info.get("details", "")
        match = pattern.search(details)
        if match and match.group(1).strip().upper() == clean_target:
            return {
                "sn": sn,
                "type": str(info.get("type", "")).strip().lower()
            }
    return None


class FWKGoldensPayload(BaseModel):
    sn: str
    site: int
    machine_id: str
    internal_code: str
    validity_minutes: Optional[int] = None


@app.post("/mes/goldens/fwk/check/", status_code=status.HTTP_200_OK)
def fwk_master_sample_check(payload: FWKGoldensPayload, conn: psycopg.Connection = Depends(get_db)):
    goldens_map = get_goldens_for_test(conn, payload.internal_code)
    
    clean_sn = payload.sn.strip()
    clean_machine_id = payload.machine_id.strip()

    if clean_sn in goldens_map:
        golden_info = goldens_map[clean_sn]
        golden_type = golden_info["type"]
        details = golden_info.get("details", "")

        expected_machine_id = extract_machine_id_from_details(details)

        if expected_machine_id is not None and expected_machine_id.upper() != clean_machine_id.upper():
            return {
                "status": status.HTTP_200_OK,
                "comment": f"Nieodpowiedni wzorzec dla danej maszyny (Wzorzec przypisany do: {expected_machine_id}, bieżąca maszyna: {clean_machine_id})",
                "result": False,
                "minutes_remaining": None
            }

        return {
            "status": status.HTTP_200_OK,
            "comment": f"Testujesz Wzorzec ({golden_type})",
            "result": True,
            "minutes_remaining": None
        }

    validity_minutes = payload.validity_minutes if payload.validity_minutes and payload.validity_minutes > 0 else 480

    standalone_info = get_standalone_golden_info(goldens_map, clean_machine_id)

    if standalone_info:
        required_types = {standalone_info["type"]}
        active_goldens_map = {standalone_info["sn"]: goldens_map[standalone_info["sn"]]}
    else:
        required_types = {"pass", "fail"}
        active_goldens_map = goldens_map

    latest_check_per_type = get_last_goldens_check(
        goldens_map=active_goldens_map,
        assembly_form_id=payload.internal_code,
        pos_in_rack=payload.site,
        id_phase=clean_machine_id,
        validity_minutes=validity_minutes
    )

    tested_types = set(latest_check_per_type.keys())
    has_required_goldens = required_types.issubset(tested_types)

    if not has_required_goldens:
        missing_types = required_types - tested_types
        missing_desc = " / ".join(missing_types).upper()
        return {
            "status": status.HTTP_200_OK,
            "comment": f"Nalezy przetestowac wzorce ({missing_desc}) [minelo wiecej niz {validity_minutes} minut]",
            "result": False,
            "minutes_remaining": 0
        }

    now = datetime.now()
    remaining_list = []
    
    for req_type in required_types:
        test_dt = latest_check_per_type[req_type]
        if test_dt.tzinfo is not None:
            test_dt = test_dt.replace(tzinfo=None)
            
        elapsed_minutes = int((now - test_dt).total_seconds() / 60)
        remaining = max(0, validity_minutes - elapsed_minutes)
        remaining_list.append(remaining)

    minutes_remaining = min(remaining_list)

    return {
        "status": status.HTTP_200_OK,
        "comment": f"Pass [Pozostalo: {minutes_remaining} min]",
        "result": True,
        "minutes_remaining": minutes_remaining
    }