import json
import os
import time
import uuid

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

REGION = os.environ["AWS_REGION"]
BUCKET_NAME = os.environ["BUCKET_NAME"]
TABLE_NAME = os.environ["TABLE_NAME"]
ALLOWED_ORIGIN = os.environ.get("ALLOWED_ORIGIN", "*")
DAILY_LIMIT = int(os.environ.get("DAILY_LIMIT", "10"))   # analyses per UTC day, for everyone combined

URL_EXPIRY_SECONDS = 300                   # upload link valid for 5 minutes
RETENTION_DAYS = 30                        # matches the S3 lifecycle rule
MAX_FILE_BYTES = 5 * 1024 * 1024           # 5 MB
MAX_JOB_DESCRIPTION_CHARS = 5000

ALLOWED_TYPES = {
    "application/pdf": "pdf",
    "image/png": "png",
    "image/jpeg": "jpg",
}

s3 = boto3.client(
    "s3",
    region_name=REGION,
    config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
)
table = boto3.resource("dynamodb").Table(TABLE_NAME)


def response(status_code, body):
    return {
        "statusCode": status_code,
        "headers": {
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": ALLOWED_ORIGIN,
        },
        "body": json.dumps(body),
    }


def reserve_daily_slot():
    """Atomically take one of today's DAILY_LIMIT slots, shared by every visitor.

    One DynamoDB row per UTC day ("quota#YYYY-MM-DD") holds a counter. The
    conditional update only succeeds while the counter is below the limit, so
    even simultaneous requests can never go past it. Returns False when today's
    slots are used up. The row expires on its own through the table's TTL.
    """
    if DAILY_LIMIT <= 0:
        return True
    today = time.strftime("%Y-%m-%d", time.gmtime())
    try:
        table.update_item(
            Key={"resumeId": f"quota#{today}"},
            UpdateExpression="ADD used :one SET expiresAt = if_not_exists(expiresAt, :expires)",
            ConditionExpression="attribute_not_exists(used) OR used < :limit",
            ExpressionAttributeValues={
                ":one": 1,
                ":limit": DAILY_LIMIT,
                ":expires": int(time.time()) + 3 * 24 * 60 * 60,
            },
        )
        return True
    except ClientError as error:
        if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise


def lambda_handler(event, context):
    # 1. Parse and validate input
    try:
        body = json.loads(event.get("body") or "{}")
    except json.JSONDecodeError:
        return response(400, {"error": "Request body must be valid JSON"})

    content_type = body.get("contentType")
    if content_type not in ALLOWED_TYPES:
        return response(400, {
            "error": "contentType must be one of: " + ", ".join(ALLOWED_TYPES)
        })

    file_size = body.get("fileSize")
    if file_size is not None:
        if not isinstance(file_size, int) or file_size <= 0:
            return response(400, {"error": "fileSize must be a positive integer"})
        if file_size > MAX_FILE_BYTES:
            return response(400, {"error": "File is too large. Maximum size is 5 MB."})

    # Daily cap, checked only after the input is valid so bad requests don't use a slot
    try:
        if not reserve_daily_slot():
            print(json.dumps({"msg": "daily_limit_reached", "limit": DAILY_LIMIT}))
            return response(429, {
                "error": f"The demo has reached today's limit of {DAILY_LIMIT} analyses. "
                         "Please try again tomorrow."
            })
    except Exception as error:
        print(json.dumps({"msg": "quota_check_failed", "error": str(error)}))
        return response(500, {"error": "Could not create upload link. Please try again."})

    target_role = str(body.get("targetRole", ""))[:100]
    job_description = str(body.get("jobDescription", ""))[:MAX_JOB_DESCRIPTION_CHARS]

    try:
        # 2. Create an ID and the S3 location
        resume_id = str(uuid.uuid4())
        s3_key = f"uploads/{resume_id}.{ALLOWED_TYPES[content_type]}"
        now = int(time.time())

        # 3. Record the request in DynamoDB
        table.put_item(Item={
            "resumeId": resume_id,
            "status": "PENDING",
            "s3Key": s3_key,
            "contentType": content_type,
            "targetRole": target_role,
            "jobDescription": job_description,
            "createdAt": now,
            "expiresAt": now + RETENTION_DAYS * 24 * 60 * 60,
        })

        # 4. Generate a temporary upload link
        upload_url = s3.generate_presigned_url(
            "put_object",
            Params={"Bucket": BUCKET_NAME, "Key": s3_key, "ContentType": content_type},
            ExpiresIn=URL_EXPIRY_SECONDS,
        )
    except Exception as error:
        print(json.dumps({"msg": "upload_url_failed", "error": str(error)}))
        return response(500, {"error": "Could not create upload link. Please try again."})

    print(json.dumps({"msg": "upload_url_created", "resumeId": resume_id, "key": s3_key}))
    return response(200, {
        "resumeId": resume_id,
        "uploadUrl": upload_url,
        "expiresIn": URL_EXPIRY_SECONDS,
    })