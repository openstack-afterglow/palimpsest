"""Atomic native admission and ordinary publication pins through two locked definers."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from types import SimpleNamespace

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from palimpsest_hub.services.native_state_connection import (
    NATIVE_API,
    NATIVE_DATABASE,
    NATIVE_DEFINER,
    NATIVE_SCHEMA_VERSION,
    NativeStateError,
    acknowledged_transaction,
    require_mariadb,
)
from palimpsest_hub.services.native_state_evidence import canonical_json
from palimpsest_hub.services.native_state_grants import NATIVE_INNER_DEFINER
from palimpsest_hub.services.native_state_reads import _project

_UUID = r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$"
_SHA = r"^sha256:[0-9a-f]{64}$"
_LABEL = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"
_ARGS = (
    ("action", "VARCHAR(6)"),
    ("instance", "CHAR(36)"),
    ("request", "CHAR(36)"),
    ("fingerprint", "CHAR(71)"),
    ("actor", "CHAR(32)"),
    ("project", "CHAR(32)"),
    ("controller", "VARCHAR(64)"),
    ("operation", "CHAR(36)"),
    ("owner", "CHAR(36)"),
    ("environment", "CHAR(36)"),
    ("generation", "VARCHAR(64)"),
    ("credential_generation", "VARCHAR(64)"),
    ("grant_digest", "CHAR(71)"),
    ("profile", "VARCHAR(64)"),
    ("profile_digest", "CHAR(71)"),
    ("image", "CHAR(36)"),
    ("manifest", "CHAR(71)"),
    ("run", "VARCHAR(71)"),
    ("display", "VARCHAR(64)"),
    ("phase", "VARCHAR(3)"),
    ("timeout", "INT UNSIGNED"),
    ("keep", "TINYINT"),
    ("epoch", "BIGINT UNSIGNED"),
    ("command", "LONGTEXT CHARACTER SET ascii"),
    ("preparation_digest", "CHAR(71)"),
    ("journal_digest", "CHAR(64)"),
    ("share", "CHAR(36)"),
    ("export", "VARCHAR(1024)"),
)
_DECL = ", ".join(f"IN p_{name} {kind}" for name, kind in _ARGS)
_VARS = ", ".join(f"p_{name}" for name, _ in _ARGS)
_RESOURCES = ("access_rules", "images", "ports", "volumes", "cpu_servers", "gpu_servers", "gpu_seconds")
_CHARGE = {
    "access_rules": "1",
    "images": "1",
    "ports": "1",
    "volumes": "1",
    "cpu_servers": "(p_phase='cpu')",
    "gpu_servers": "(p_phase='gpu')",
    "gpu_seconds": "IF(p_phase='gpu', v_max_seconds, 0)",
}
_LIMITS = {
    key: f"CAST(JSON_VALUE(v_approval, '$.limits.{key}') AS UNSIGNED)" for key in _RESOURCES if key != "gpu_seconds"
} | {"gpu_seconds": "CAST(JSON_VALUE(v_approval, '$.max_gpu_seconds') AS UNSIGNED)"}
_NEXT = {key: f"(COALESCE(JSON_VALUE(v_usage, '$.{key}'), 0) + {_CHARGE[key]})" for key in _RESOURCES}
_BOUNDS = " OR ".join(f"{_LIMITS[key]} IS NULL OR {_NEXT[key]} > {_LIMITS[key]}" for key in _RESOURCES)
_SET_USAGE = ", ".join(f"'$.{key}', {_NEXT[key]}" for key in _RESOURCES)
_DEBIT = ", ".join(f"'{key}', {_CHARGE[key]}" for key in _RESOURCES)

# Both accept paths project only the state written by their own transaction.
# The SQL definer never returns command envelopes, run details or approval data.
_PROJECTION_COLUMNS = (
    "id, request_id, display_name, image_id, manifest_digest, profile, status, server_id, run_id, error_code, "
    "retain_requested, historical, created_at, updated_at, sql_journal_json, project_id, created_by"
)
_INITIAL_PROJECTION = """
    JSON_OBJECT(
        'id',id,'request_id',request_id,'display_name',display_name,'image_id',image_id,
        'manifest_digest',manifest_digest,'profile',profile,'status',status,'server_id',server_id,
        'run_id',run_id,'error_code',error_code,'retain_requested',retain_requested,'historical',historical,
        'created_at',created_at,'updated_at',updated_at,
        'sql_journal_json',CAST(JSON_OBJECT(
            'allocation_deadline',JSON_EXTRACT(sql_journal_json,'$.allocation_deadline'),
            'verified_result',JSON_EXTRACT(sql_journal_json,'$.verified_result')
        ) AS CHAR)
    )
"""


_INNER = f"""
CREATE DEFINER='{NATIVE_INNER_DEFINER}'@'%' PROCEDURE palimpsest_native_admit_inner(
    {_DECL}, IN p_migration_pin CHAR(71), IN p_composition_pin CHAR(71),
    IN p_publication_sha CHAR(64), IN p_storage_sha CHAR(64),
    OUT o_result VARCHAR(16), OUT o_instance CHAR(36), OUT o_fence BIGINT UNSIGNED, OUT o_projection LONGTEXT
) SQL SECURITY DEFINER MODIFIES SQL DATA
admit: BEGIN
    DECLARE v_installation CHAR(36);
    DECLARE v_epoch BIGINT UNSIGNED;
    DECLARE v_state VARCHAR(16);
    DECLARE v_bound_manifest CHAR(71);
    DECLARE v_previous CHAR(36);
    DECLARE v_existing CHAR(36);
    DECLARE v_actor CHAR(32);
    DECLARE v_fingerprint CHAR(71);
    DECLARE v_historical BOOLEAN;
    DECLARE v_grant VARCHAR(64);
    DECLARE v_original_grant VARCHAR(64);
    DECLARE v_link_count INT;
    DECLARE v_recovery LONGTEXT;
    DECLARE v_selected VARCHAR(64);
    DECLARE v_approval LONGTEXT;
    DECLARE v_usage LONGTEXT;
    DECLARE v_charge LONGTEXT;
    DECLARE v_grant_state VARCHAR(16);
    DECLARE v_expiry BIGINT UNSIGNED;
    DECLARE v_cleanup BIGINT UNSIGNED;
    DECLARE v_deadline BIGINT UNSIGNED;
    DECLARE v_max_seconds INT UNSIGNED;
    DECLARE v_now BIGINT UNSIGNED DEFAULT CAST(UNIX_TIMESTAMP(CURRENT_TIMESTAMP(6))*1000000 AS UNSIGNED);
    SET o_result='conflict', o_instance=NULL, o_fence=NULL, o_projection=NULL;
    IF NOT COALESCE(p_action IN ('create','resume','delete'), FALSE)
       OR NOT COALESCE(p_instance REGEXP '{_UUID}' AND p_operation REGEXP '{_UUID}' AND p_owner REGEXP '{_UUID}', FALSE)
       OR NOT COALESCE(p_actor REGEXP '^[0-9a-f]{{32}}$' AND p_project REGEXP '^[0-9a-f]{{32}}$', FALSE)
       OR NOT COALESCE(p_environment REGEXP '{_UUID}' AND p_image REGEXP '{_UUID}' AND p_share REGEXP '{_UUID}', FALSE)
       OR NOT COALESCE(p_controller REGEXP '{_LABEL}' AND p_profile REGEXP '{_LABEL}' AND p_generation REGEXP '{_LABEL}'
                        AND p_credential_generation REGEXP '{_LABEL}', FALSE)
       OR NOT COALESCE(p_fingerprint REGEXP '{_SHA}' AND p_grant_digest REGEXP '{_SHA}' AND p_profile_digest REGEXP '{_SHA}'
                        AND p_manifest REGEXP '{_SHA}' AND p_preparation_digest REGEXP '{_SHA}', FALSE)
       OR (p_action<>'delete' AND NOT COALESCE(
           p_publication_sha REGEXP '^[0-9a-f]{{64}}$' AND p_storage_sha REGEXP '^[0-9a-f]{{64}}$',FALSE))
       OR (p_action='delete' AND p_request IS NOT NULL)
       OR (p_action<>'delete' AND NOT COALESCE(p_request REGEXP '{_UUID}', FALSE)) THEN
        LEAVE admit;
    END IF;
    UPDATE palimpsest_native_admission_mutex SET revision=revision+1 WHERE name='build-api:native-admission';
    IF ROW_COUNT()<>1 THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native admission mutex is missing';
    END IF;
    SELECT s.installation_id, s.journal_epoch INTO v_installation, v_epoch
        FROM palimpsest_native_state_schema s
        JOIN palimpsest_native_admin_receipts a ON a.installation_id=s.installation_id
            AND a.receipt_digest=s.activation_receipt AND a.action='activate'
        WHERE s.singleton=1 AND s.schema_version={NATIVE_SCHEMA_VERSION} AND s.writer_protocol={NATIVE_SCHEMA_VERSION}
            AND s.custody_mode='sql_active' FOR UPDATE;
    IF v_installation IS NULL THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native authority not active';
    END IF;
    -- Request IDs are immutable across both request types, regardless of expiry or current profile selection.
    IF p_action <> 'delete' THEN
        SELECT id, created_by, request_digest, historical INTO v_existing, v_actor, v_fingerprint, v_historical
            FROM palimpsest_native_instances WHERE project_id=p_project AND request_id=p_request;
        IF v_existing IS NOT NULL THEN
            IF p_action='create' AND NOT v_historical AND v_actor=p_actor AND v_fingerprint=p_fingerprint THEN
                SET o_result='replay', o_instance=v_existing;
            END IF;
            LEAVE admit;
        END IF;
        SELECT r.instance_id, i.created_by, r.request_digest, i.historical
            INTO v_existing, v_actor, v_fingerprint, v_historical FROM palimpsest_native_resume_requests r
            JOIN palimpsest_native_instances i ON i.id=r.instance_id WHERE r.project_id=p_project AND r.request_id=p_request;
        IF v_existing IS NOT NULL THEN
            IF p_action='resume' AND NOT v_historical AND v_existing=p_instance AND v_actor=p_actor AND v_fingerprint=p_fingerprint THEN
                SET o_result='replay', o_instance=v_existing;
            END IF;
            LEAVE admit;
        END IF;
    END IF;
    SELECT e.state, e.operation_id, e.grant_id, e.fence, b.manifest_digest
        INTO v_state, v_previous, v_selected, o_fence, v_bound_manifest
        FROM palimpsest_native_environments e JOIN palimpsest_native_preparations p
          ON p.environment_id=e.environment_id AND p.generation=e.preparation_generation
        JOIN palimpsest_native_bindings b ON b.environment_id=e.environment_id
          AND BINARY b.profile_alias=BINARY p_profile AND BINARY b.profile_digest=BINARY p_profile_digest
        WHERE e.environment_id=p_environment AND e.preparation_generation=p_generation
          AND e.project_id=p_project AND e.user_id=p_actor AND e.share_id=p_share AND BINARY e.export_path=BINARY p_export
          AND p.credential_generation=p_credential_generation AND p.preparation_digest=p_preparation_digest FOR UPDATE;
    IF v_state IS NULL OR v_state<>'ready' OR v_previous IS NOT NULL THEN
        LEAVE admit;
    END IF;
    IF p_action='create' THEN
        SET v_grant=v_selected;
    ELSE
        SELECT grant_id INTO v_original_grant FROM palimpsest_native_instances
            WHERE id=p_instance AND project_id=p_project AND created_by=p_actor AND NOT historical;
        SET v_grant=v_original_grant;
        IF p_action='delete' AND NOT EXISTS (
            SELECT 1 FROM palimpsest_native_grants g JOIN palimpsest_native_grant_usage u
               ON u.environment_id=g.environment_id AND u.grant_id=g.grant_id
            WHERE g.environment_id=p_environment AND g.grant_id=v_original_grant
               AND g.cleanup_expires_us>v_now AND u.state<>'historical'
        ) THEN
            SELECT COUNT(*), MIN(g.grant_id) INTO v_link_count, v_grant FROM palimpsest_native_grants g
                JOIN palimpsest_native_grant_usage u ON u.environment_id=g.environment_id AND u.grant_id=g.grant_id
            WHERE g.environment_id=p_environment AND u.state='eligible' AND g.cleanup_expires_us>v_now
                AND JSON_EQUALS(JSON_EXTRACT(g.approval_json,'$.actions'),JSON_ARRAY('cleanup'))
                AND JSON_VALUE(g.approval_json,'$.cleanup_of_grant_id')=v_original_grant;
            IF v_link_count<>1 THEN LEAVE admit; END IF;
        END IF;
    END IF;
    SELECT g.approval_json, g.expires_us, g.cleanup_expires_us, u.state, u.usage_json
        INTO v_approval, v_expiry, v_cleanup, v_grant_state, v_usage
        FROM palimpsest_native_grants g JOIN palimpsest_native_grant_usage u
          ON u.environment_id=g.environment_id AND u.grant_id=g.grant_id
        WHERE g.environment_id=p_environment AND g.grant_id=v_grant AND g.digest=p_grant_digest FOR UPDATE;
    IF v_approval IS NULL OR NOT (JSON_VALUE(v_approval, '$.preparation_generation') <=> p_generation)
       OR v_cleanup<=v_now OR NOT JSON_CONTAINS(JSON_EXTRACT(v_approval, '$.actions'), '"cleanup"')
       OR (p_action<>'delete' AND (v_grant_state<>'eligible' OR v_expiry<=v_now OR
            NOT JSON_CONTAINS(JSON_EXTRACT(v_approval, '$.actions'), '"run"'))) THEN
        LEAVE admit;
    END IF;
    IF p_action<>'delete' THEN
        CALL palimpsest_native_recovery_snapshot(p_environment,p_generation,v_recovery);
        IF v_recovery IS NULL OR ((COALESCE(JSON_LENGTH(JSON_EXTRACT(v_recovery,'$.runs')),0)>0
                OR JSON_CONTAINS_PATH(v_approval,'one','$.recovery'))
           AND NOT COALESCE(JSON_EQUALS(JSON_EXTRACT(v_approval,'$.recovery'),v_recovery),FALSE)) THEN
            LEAVE admit;
        END IF;
    END IF;
    SET v_max_seconds=JSON_VALUE(v_approval, '$.max_seconds');
    IF p_action='create' THEN
        IF NOT COALESCE(p_run REGEXP '^native-[0-9a-f]{{32}}$' AND p_display REGEXP '{_LABEL}'
               AND p_phase IN ('cpu','gpu') AND p_keep IN (0,1) AND p_epoch=v_epoch AND p_timeout>=1
               AND p_timeout + JSON_VALUE(v_approval, '$.cleanup_reserve_seconds') < v_max_seconds, FALSE)
           OR (p_keep=1 AND NOT (JSON_EXTRACT(v_approval, '$.allow_retained') <=> 'true'))
           OR NOT (JSON_EXTRACT(v_approval, '$.allow_path_scoped_ceph') <=> 'true')
           OR NOT (JSON_VALUE(v_approval, CONCAT('$.flavors.', p_phase)) REGEXP '{_UUID}')
           OR (v_bound_manifest IS NOT NULL AND (BINARY p_manifest<>BINARY v_bound_manifest
                OR JSON_CONTAINS_PATH(v_approval,'one','$.source_project_id')))
           OR NOT (JSON_VALUE(v_approval, '$.source_digest') <=> p_manifest OR
                (JSON_VALUE(v_approval, '$.source_project_id') <=> p_project AND p_phase='cpu'))
           OR NOT COALESCE(OCTET_LENGTH(p_command) BETWEEN 1 AND 100000 AND JSON_VALID(p_command)
                AND JSON_TYPE(p_command)='OBJECT' AND JSON_LENGTH(p_command)=3
                AND JSON_VALUE(p_command,'$.version')=1 AND JSON_VALUE(p_command,'$.key_id') REGEXP '{_LABEL}'
                AND JSON_VALUE(p_command,'$.box') REGEXP '^[A-Za-z0-9+/]+={{0,2}}$', FALSE)
           OR NOT EXISTS (SELECT 1 FROM palimpsest_native_journal_keys WHERE epoch=v_epoch AND cutoff IS NULL
                           AND key_id=JSON_VALUE(p_command,'$.key_id'))
           OR EXISTS (SELECT 1 FROM palimpsest_native_instances WHERE environment_id=p_environment
                        AND NOT historical AND status IN ('creating','retained','resuming','deleting','held'))
           OR (p_phase='gpu' AND EXISTS (SELECT 1 FROM palimpsest_native_instances WHERE NOT historical
                        AND status IN ('creating','retained','resuming','deleting','held')
                        AND JSON_VALUE(sql_journal_json,'$.phase')='gpu'))
           OR (p_phase='gpu' AND NOT EXISTS (SELECT 1 FROM palimpsest_native_instances i
                WHERE i.environment_id=p_environment AND i.preparation_generation=p_generation AND NOT i.historical
                    AND i.status='deleted' AND i.manifest_digest=p_manifest
                    AND JSON_VALUE(i.sql_journal_json,'$.run.phase')='cpu'
                    AND JSON_VALUE(i.sql_journal_json,'$.run.outcome')='success'
                    AND JSON_VALUE(i.sql_journal_json,'$.run.package_sha256')=JSON_VALUE(v_approval,'$.source_package_sha256')
                    AND JSON_EXTRACT(i.sql_journal_json,'$.verified_result.success')='true'))
           OR {_BOUNDS} THEN
            LEAVE admit;
        END IF;
        SET v_deadline=v_now+v_max_seconds*1000000;
        IF v_deadline>v_expiry THEN LEAVE admit; END IF;
        INSERT INTO palimpsest_native_instances
            (id, environment_id, preparation_generation, grant_id, run_id, project_id, created_by, request_id,
             request_digest, profile, profile_digest, image_id, manifest_digest, display_name, retain_requested,
             status, protected_command, sql_journal_json, created_at, updated_at)
            VALUES (p_instance,p_environment,p_generation,v_grant,p_run,p_project,p_actor,p_request,
                    p_fingerprint,p_profile,p_profile_digest,p_image,p_manifest,p_display,p_keep,'creating',p_command,
                    JSON_OBJECT('phase',p_phase,'timeout',CAST(p_timeout AS UNSIGNED),
                                'journal_epoch',CAST(p_epoch AS UNSIGNED),
                                'allocation_deadline',v_deadline DIV 1000000,
                                'migration_report',p_migration_pin,'composition_report',p_composition_pin,
                                'publication_sha',p_publication_sha,'storage_sha',p_storage_sha),
                    UTC_TIMESTAMP(6),UTC_TIMESTAMP(6));
        SET v_charge=JSON_OBJECT({_DEBIT},'boot_gib',JSON_VALUE(v_approval,'$.boot_gib'),'runtime_seconds',v_max_seconds);
        INSERT INTO palimpsest_native_grant_debits (environment_id,grant_id,run_id,charge_json,debit_digest,created_us)
            VALUES (p_environment,v_grant,p_run,v_charge,
                    CONCAT('sha256:',SHA2(CONCAT(p_environment,'/',v_grant,'/',p_run,'/',v_charge),256)),v_now);
        UPDATE palimpsest_native_grant_usage SET usage_json=JSON_SET(v_usage,{_SET_USAGE})
            WHERE environment_id=p_environment AND grant_id=v_grant;
    ELSE
        SET v_state=NULL;
        SELECT status, CAST(JSON_VALUE(sql_journal_json,'$.allocation_deadline') AS UNSIGNED) * 1000000
            INTO v_state, v_deadline FROM palimpsest_native_instances
            WHERE id=p_instance AND NOT historical AND environment_id=p_environment AND grant_id=v_original_grant
              AND project_id=p_project AND created_by=p_actor AND profile=p_profile AND profile_digest=p_profile_digest
              AND preparation_generation=p_generation AND image_id=p_image AND manifest_digest=p_manifest
              AND (p_action='delete' OR (
                   JSON_VALUE(sql_journal_json,'$.migration_report') <=> p_migration_pin
                   AND JSON_VALUE(sql_journal_json,'$.composition_report') <=> p_composition_pin
                   AND JSON_VALUE(sql_journal_json,'$.publication_sha') <=> p_publication_sha
                   AND JSON_VALUE(sql_journal_json,'$.storage_sha') <=> p_storage_sha))
              AND (SHA2(sql_journal_json,256) <=> p_journal_digest) FOR UPDATE;
        IF p_action='delete' AND v_state='deleted' THEN
            SET o_result='replay', o_instance=p_instance;
            LEAVE admit;
        END IF;
        IF v_state IS NULL OR (p_action='resume' AND (v_state<>'retained' OR v_deadline IS NULL OR v_deadline<=v_now OR v_deadline>v_expiry))
           OR (p_action='delete' AND v_state NOT IN ('retained','error')) THEN
            LEAVE admit;
        END IF;
        IF p_action='resume' THEN
            INSERT INTO palimpsest_native_resume_requests
                (project_id,request_id,instance_id,request_digest,approval_digest,created_at)
                VALUES (p_project,p_request,p_instance,p_fingerprint,p_grant_digest,UTC_TIMESTAMP(6));
        ELSE
            SET v_deadline=v_cleanup;
        END IF;
        UPDATE palimpsest_native_instances SET status=IF(p_action='resume','resuming','deleting'),
            error_code=NULL, updated_at=UTC_TIMESTAMP(6) WHERE id=p_instance;
    END IF;
    UPDATE palimpsest_native_state_schema SET revision=revision+1 WHERE singleton=1;
    UPDATE palimpsest_native_grant_usage SET revision=revision+1 WHERE environment_id=p_environment AND grant_id=v_grant;
    SET o_fence=o_fence+1;
    UPDATE palimpsest_native_environments SET revision=revision+1, fence=o_fence, operation_id=p_operation, state='owned'
        WHERE environment_id=p_environment;
    INSERT INTO palimpsest_native_operations
        (id,environment_id,fence,instance_id,owner_nonce,project_id,user_id,controller_id,grant_id,action,intent_digest,
         phase,deadline_us,resume_request_id)
        VALUES (p_operation,p_environment,o_fence,p_instance,p_owner,p_project,p_actor,p_controller,v_grant,p_action,
                p_fingerprint,'accepted',v_deadline,IF(p_action='resume',p_request,NULL));
    SELECT {_INITIAL_PROJECTION} INTO o_projection FROM palimpsest_native_instances
        WHERE id=p_instance AND project_id=p_project AND created_by=p_actor AND NOT historical;
    SET o_result='accepted', o_instance=p_instance;
END
"""

_IMAGES = "palimpsest_hub_published_images"
_MEMBERS = "palimpsest_hub_image_memberships"
_ORIGINS = "palimpsest_hub_image_origins"
_MIGRATIONS = "palimpsest_hub_migration_records"
_COMPOSITIONS = "palimpsest_hub_composition_records"
_READ_COLUMNS = {
    _IMAGES: "id, visibility, created_by, project_id, manifest_digest, manifest_json, storage_binding_json",
    _MEMBERS: "image_id, ordinal, blob_digest",
    _ORIGINS: "image_id, kind",
    _MIGRATIONS: "image_id, manifest_digest, seal",
    _COMPOSITIONS: "image_id, manifest_digest, seal",
}
_WRITE_COLUMNS = {
    "palimpsest_runtime_blob_references": "resource_kind,resource_id,digest,created_at",
    "palimpsest_hub_migration_audit": "id,image_id,project,actor,operation_id,instance_id,action,report_digest,reason,created_at",
    "palimpsest_hub_composition_audit": "id,image_id,project,actor,operation_id,instance_id,action,report_digest,acknowledgement_digest,created_at",
}


def _schema_fingerprint(general_database: str) -> str:
    # Bind the ordinary schema contract visible to the outer definer, not an
    # application-supplied version or the current default schema.
    column_pairs = ",".join(
        f"('{table}','{column.strip()}')"
        for table, columns in (_READ_COLUMNS | _WRITE_COLUMNS).items()
        for column in columns.split(",")
    )
    return (
        "SELECT SHA2(GROUP_CONCAT(CONCAT_WS('/', c.TABLE_NAME,c.COLUMN_NAME,c.ORDINAL_POSITION,c.COLUMN_TYPE,"
        "c.IS_NULLABLE,COALESCE(c.COLLATION_NAME,''),c.COLUMN_KEY,c.EXTRA) "
        "ORDER BY BINARY c.TABLE_NAME,c.ORDINAL_POSITION SEPARATOR '\\n'),256) "
        "FROM information_schema.COLUMNS c JOIN information_schema.TABLES t "
        "ON t.TABLE_SCHEMA=c.TABLE_SCHEMA AND t.TABLE_NAME=c.TABLE_NAME "
        f"WHERE BINARY c.TABLE_SCHEMA='{general_database}' AND t.TABLE_TYPE='BASE TABLE' AND t.ENGINE='InnoDB' "
        f"AND (c.TABLE_NAME,c.COLUMN_NAME) IN ({column_pairs}) HAVING COUNT(*)={column_pairs.count('),(') + 1}"
    )


def _outer(general: str, fingerprint_sql: str, schema_fingerprint: str) -> str:
    return f"""
CREATE DEFINER='{NATIVE_DEFINER}'@'%' PROCEDURE palimpsest_native_admit(
    {_DECL}, IN p_publication_sha CHAR(64), IN p_storage_sha CHAR(64), IN p_blobs LONGTEXT CHARACTER SET ascii,
    IN p_migration_sha CHAR(64), IN p_migration_report CHAR(71), IN p_migration_reason VARCHAR(40),
    IN p_composition_sha CHAR(64), IN p_composition_report CHAR(71), IN p_ack CHAR(71)
) SQL SECURITY DEFINER MODIFIES SQL DATA
BEGIN
    DECLARE v_result VARCHAR(16);
    DECLARE v_instance CHAR(36);
    DECLARE v_fence BIGINT UNSIGNED;
    DECLARE v_projection LONGTEXT;
    DECLARE v_publication_sha CHAR(64);
    DECLARE v_storage_sha CHAR(64);
    DECLARE v_origin VARCHAR(24);
    DECLARE v_migration_sha CHAR(64);
    DECLARE v_migration_report CHAR(71);
    DECLARE v_composition_sha CHAR(64);
    DECLARE v_composition_report CHAR(71);
    DECLARE v_ack CHAR(71);
    CALL palimpsest_native_admit_inner({_VARS}, p_migration_report, p_composition_report, p_publication_sha,
                                      p_storage_sha, v_result, v_instance, v_fence, v_projection);
    IF v_result='accepted' AND p_action<>'delete' THEN
        IF NOT (({fingerprint_sql}) <=> '{schema_fingerprint}') THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native admission ordinary schema contract changed';
        END IF;
        SELECT SHA2(manifest_json,256), SHA2(storage_binding_json,256)
            INTO v_publication_sha, v_storage_sha FROM {general}.{_IMAGES}
            WHERE id=p_image AND BINARY manifest_digest=BINARY p_manifest AND (visibility='public'
                OR (visibility='private' AND BINARY created_by=BINARY p_actor)
                OR (visibility='internal' AND BINARY project_id=BINARY p_project)) FOR UPDATE;
        SELECT kind INTO v_origin FROM {general}.{_ORIGINS} WHERE image_id=p_image FOR UPDATE;
        SELECT SHA2(seal,256), JSON_VALUE(seal,'$.digest') INTO v_migration_sha, v_migration_report
            FROM {general}.{_MIGRATIONS} WHERE image_id=p_image AND BINARY manifest_digest=BINARY p_manifest FOR UPDATE;
        SELECT SHA2(seal,256), JSON_VALUE(seal,'$.assessment.report_digest'), JSON_VALUE(seal,'$.assessment.acknowledgement_digest')
            INTO v_composition_sha, v_composition_report, v_ack FROM {general}.{_COMPOSITIONS}
            WHERE image_id=p_image AND BINARY manifest_digest=BINARY p_manifest FOR UPDATE;
        IF v_publication_sha IS NULL OR NOT (v_publication_sha <=> p_publication_sha)
           OR NOT (v_storage_sha <=> p_storage_sha) OR v_origin <=> 'devcontainer'
           OR NOT (v_migration_sha <=> p_migration_sha AND v_migration_report <=> p_migration_report)
           OR NOT (v_composition_sha <=> p_composition_sha AND v_composition_report <=> p_composition_report AND v_ack <=> p_ack)
           OR (v_migration_sha IS NOT NULL AND NOT COALESCE(v_migration_report REGEXP '{_SHA}',FALSE))
           OR (v_composition_sha IS NOT NULL AND NOT COALESCE(v_composition_report REGEXP '{_SHA}',FALSE))
           OR (v_ack IS NOT NULL AND NOT COALESCE(v_ack REGEXP '{_SHA}',FALSE))
           OR (v_migration_report IS NOT NULL AND NOT COALESCE(p_migration_reason REGEXP '^[a-z0-9_-]{{1,40}}$',FALSE))
           OR NOT COALESCE(JSON_VALID(p_blobs) AND JSON_TYPE(p_blobs)='ARRAY' AND JSON_LENGTH(p_blobs) BETWEEN 1 AND 128,FALSE)
           OR EXISTS (SELECT 1 FROM {general}.{_MEMBERS} WHERE image_id=p_image
                       AND NOT JSON_CONTAINS(p_blobs,JSON_QUOTE(blob_digest)))
           OR (SELECT COUNT(DISTINCT blob_digest) FROM {general}.{_MEMBERS} WHERE image_id=p_image)<>JSON_LENGTH(p_blobs) THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native publication preflight binding changed';
        END IF;
        IF p_action='create' THEN
            INSERT INTO {general}.palimpsest_runtime_blob_references (resource_kind,resource_id,digest,created_at)
                SELECT DISTINCT 'native-instance', p_instance, blob_digest, UTC_TIMESTAMP(6)
                    FROM {general}.{_MEMBERS} WHERE image_id=p_image;
        END IF;
        IF v_migration_report IS NOT NULL THEN
            INSERT INTO {general}.palimpsest_hub_migration_audit
                (id,image_id,project,actor,operation_id,instance_id,action,report_digest,reason,created_at)
                VALUES (p_operation,p_image,p_project,p_actor,p_request,p_instance,IF(p_action='create','start','resume'),
                        v_migration_report,p_migration_reason,UTC_TIMESTAMP(6));
        END IF;
        IF v_composition_report IS NOT NULL THEN
            INSERT INTO {general}.palimpsest_hub_composition_audit
                (id,image_id,project,actor,operation_id,instance_id,action,report_digest,acknowledgement_digest,created_at)
                VALUES (p_operation,p_image,p_project,p_actor,p_request,p_instance,IF(p_action='create','start','resume'),
                        v_composition_report,v_ack,UTC_TIMESTAMP(6));
        END IF;
    END IF;
    SELECT v_result AS verdict, v_instance AS instance_id, v_fence AS fence, v_projection AS projection;
END
"""


async def install_admission_routines(ddl: AsyncConnection, general_database: str) -> None:
    await require_mariadb(ddl)
    if (
        await ddl.scalar(text("SELECT DATABASE()")) != NATIVE_DATABASE
        or general_database == NATIVE_DATABASE
        or re.fullmatch(r"[A-Za-z0-9_]{1,64}", general_database) is None
    ):
        raise NativeStateError("admission requires the exact two native and ordinary MariaDB schemas")
    general = f"`{general_database}`"
    inner = f"'{NATIVE_INNER_DEFINER}'@'%'"
    outer = f"'{NATIVE_DEFINER}'@'%'"
    permissions = {
        "admission_mutex": "SELECT (name, revision), UPDATE (revision)",
        "state_schema": "SELECT (journal_epoch), UPDATE (revision)",
        "bindings": "SELECT (environment_id, profile_alias, profile_digest, manifest_digest)",
        "environments": "SELECT (share_id, export_path), UPDATE (fence, operation_id, state, revision)",
        "preparations": "SELECT (preparation_digest, credential_generation)",
        "instances": f"SELECT (request_digest, grant_id, profile_digest, preparation_generation, {_PROJECTION_COLUMNS}), INSERT",
        "resume_requests": "SELECT (project_id, request_id, instance_id, request_digest), INSERT",
        "grant_usage": "SELECT (usage_json), UPDATE (usage_json)",
        "grant_debits": "INSERT",
        "operations": "INSERT",
    }
    for suffix, privilege in permissions.items():
        await ddl.execute(text(f"GRANT {privilege} ON {NATIVE_DATABASE}.palimpsest_native_{suffix} TO {inner}"))
    for table, columns in _READ_COLUMNS.items():
        if (
            await ddl.scalar(
                text("SELECT TABLE_TYPE FROM information_schema.TABLES WHERE TABLE_SCHEMA=:db AND TABLE_NAME=:table"),
                {"db": general_database, "table": table},
            )
            != "BASE TABLE"
        ):
            raise NativeStateError("ordinary admission bindings must be base tables")
        await ddl.execute(text(f"GRANT SELECT ({columns}) ON {general}.{table} TO {outer}"))
    for table, columns in _WRITE_COLUMNS.items():
        await ddl.execute(text(f"GRANT INSERT ({columns}) ON {general}.{table} TO {outer}"))
    fingerprint_sql = _schema_fingerprint(general_database)
    schema_fingerprint = await ddl.scalar(text(fingerprint_sql))
    if not isinstance(schema_fingerprint, str) or re.fullmatch(r"[a-f0-9]{64}", schema_fingerprint) is None:
        raise NativeStateError("ordinary admission schema contract is incomplete")
    for suffix in ("admit", "admit_inner"):
        await ddl.execute(text(f"DROP PROCEDURE IF EXISTS {NATIVE_DATABASE}.palimpsest_native_{suffix}"))
    await ddl.execute(text(_INNER))
    await ddl.execute(
        text(f"GRANT EXECUTE ON PROCEDURE {NATIVE_DATABASE}.palimpsest_native_admit_inner TO {inner}, {outer}")
    )
    await ddl.execute(text(_outer(general, fingerprint_sql, schema_fingerprint)))
    await ddl.execute(
        text(f"GRANT EXECUTE ON PROCEDURE {NATIVE_DATABASE}.palimpsest_native_admit TO {outer}, '{NATIVE_API}'@'%'")
    )


@dataclass(frozen=True, slots=True)
class Admission:
    verdict: str
    instance_id: str | None
    fence: int | None
    projection: dict | None = None

    @classmethod
    def from_row(cls, row, *, accepted_status: str) -> Admission:
        if row.verdict != "accepted":
            return cls(row.verdict, row.instance_id, row.fence)
        try:
            document = json.loads(row.projection)
            if document["id"] != row.instance_id or document["status"] != accepted_status:
                raise ValueError
            for key in ("created_at", "updated_at"):
                document[key] = datetime.fromisoformat(document[key])
            projection = _project(SimpleNamespace(**document))
        except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
            raise NativeStateError("native admission returned a mismatched initial projection") from None
        return cls(row.verdict, row.instance_id, row.fence, projection)


_PUBLIC_ARGS = (
    "publication_sha",
    "storage_sha",
    "blobs",
    "migration_sha",
    "migration_report",
    "migration_reason",
    "composition_sha",
    "composition_report",
    "ack",
)
_CALL = text(
    "CALL palimpsest_native_admit("
    + ", ".join(f":{key}" for key in (*[name for name, _ in _ARGS], *_PUBLIC_ARGS))
    + ")"
)


async def admit(engine: AsyncEngine, plan: dict) -> Admission:
    """Return the fence and initial projection only after commit acknowledgement."""
    parameters = {key: plan.get(key) for key in (*[name for name, _ in _ARGS], *_PUBLIC_ARGS)}
    for key in ("command", "blobs"):
        if parameters[key] is not None:
            parameters[key] = canonical_json(parameters[key]).decode()

    async def execute(connection: AsyncConnection) -> Admission:
        row = (await connection.execute(_CALL, parameters)).one()
        if row.verdict == "accepted" and (
            row.instance_id != plan["instance"] or type(row.fence) is not int or row.fence < 1
        ):
            raise NativeStateError("native admission returned a mismatched fence")
        return Admission.from_row(
            row, accepted_status={"create": "creating", "resume": "resuming", "delete": "deleting"}[plan["action"]]
        )

    return await acknowledged_transaction(engine, execute)
