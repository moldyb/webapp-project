import sqlite3
import shutil
import csv
import io
from fastapi import FastAPI, HTTPException, Header, Request, UploadFile, File, Form, Query
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel
from typing import Optional, List
import os
import datetime
import uuid

UPLOADS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "uploads")
os.makedirs(UPLOADS_DIR, exist_ok=True)

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

DB_FILE = "database.db"

def get_db():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_db()
    cursor = conn.cursor()
    
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        email TEXT UNIQUE NOT NULL,
        password TEXT NOT NULL,
        role TEXT NOT NULL
    )
    """)
    
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        category TEXT NOT NULL,
        date TEXT NOT NULL,
        location TEXT NOT NULL,
        description TEXT NOT NULL,
        type TEXT NOT NULL,
        status TEXT NOT NULL,
        user_id INTEGER NOT NULL,
        image_url TEXT,
        shelf_no TEXT,
        created_at TEXT NOT NULL,
        FOREIGN KEY (user_id) REFERENCES users(id)
    )
    """)
    
    # Migrate: add image_url column if missing (for existing databases)
    try:
        cursor.execute("ALTER TABLE items ADD COLUMN image_url TEXT")
    except sqlite3.OperationalError:
        pass  # column already exists
    
    # Migrate: add shelf_no column if missing
    try:
        cursor.execute("ALTER TABLE items ADD COLUMN shelf_no TEXT")
    except sqlite3.OperationalError:
        pass  # column already exists
    
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS claims (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        item_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        description TEXT NOT NULL,
        status TEXT NOT NULL,
        created_at TEXT NOT NULL,
        proof_url TEXT,
        FOREIGN KEY (item_id) REFERENCES items(id),
        FOREIGN KEY (user_id) REFERENCES users(id)
    )
    """)

    # Smart QR Tags table
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS qr_tags (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tag_id TEXT UNIQUE NOT NULL,
        item_name TEXT NOT NULL,
        owner_id INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'active',
        finder_message TEXT,
        finder_action TEXT,
        found_at TEXT,
        created_at TEXT NOT NULL,
        FOREIGN KEY (owner_id) REFERENCES users(id)
    )
    """)

    # Notifications table for QR tag events
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS qr_notifications (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        tag_id TEXT NOT NULL,
        type TEXT NOT NULL,
        message TEXT NOT NULL,
        is_read INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        FOREIGN KEY (user_id) REFERENCES users(id)
    )
    """)

    # Handovers table — logs item collection events
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS handovers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        item_id INTEGER NOT NULL,
        claim_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        handed_at TEXT NOT NULL,
        FOREIGN KEY (item_id) REFERENCES items(id),
        FOREIGN KEY (claim_id) REFERENCES claims(id),
        FOREIGN KEY (user_id) REFERENCES users(id)
    )
    """)
    
    # Insert default admin if not exists
    cursor.execute("SELECT * FROM users WHERE email = 'admin@iub'")
    if not cursor.fetchone():
        cursor.execute("INSERT INTO users (name, email, password, role) VALUES ('Admin', 'admin@iub', '1234', 'admin')")
        
    conn.commit()
    conn.close()

init_db()

# Models
class LoginReq(BaseModel):
    email: str
    password: str
    role: str

class SignupReq(BaseModel):
    name: str
    email: str
    password: str
    role: str

# ReportReq is now handled via Form fields to support file upload

class ClaimReq(BaseModel):
    item_id: int
    description: str

class StatusUpdateReq(BaseModel):
    status: str

class QrTagCreateReq(BaseModel):
    item_name: str

class QrFinderActionReq(BaseModel):
    message: Optional[str] = ""
    action: str  # "admin_office" or "message_only"

# Endpoints
@app.post("/api/auth/login")
def login(req: LoginReq):
    conn = get_db()
    user = conn.execute("SELECT * FROM users WHERE email = ? AND password = ? AND role = ?", (req.email, req.password, req.role)).fetchone()
    conn.close()
    if user:
        return {"id": user['id'], "name": user['name'], "email": user['email'], "role": user['role']}
    raise HTTPException(status_code=401, detail="Invalid credentials")

@app.post("/api/auth/signup")
def signup(req: SignupReq):
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("INSERT INTO users (name, email, password, role) VALUES (?, ?, ?, ?)", (req.name, req.email, req.password, req.role))
        conn.commit()
        user_id = cursor.lastrowid
        conn.close()
        return {"id": user_id, "name": req.name, "email": req.email, "role": req.role}
    except sqlite3.IntegrityError:
        conn.close()
        raise HTTPException(status_code=400, detail="Email already exists")

@app.post("/api/items")
async def report_item(
    name: str = Form(...),
    category: str = Form(...),
    date: str = Form(...),
    location: str = Form(...),
    description: str = Form(...),
    type: str = Form(...),
    x_user_id: int = Header(None),
    image: Optional[UploadFile] = File(None)
):
    if not x_user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")
    
    image_url = None
    if image and image.filename:
        ext = os.path.splitext(image.filename)[1] or ".jpg"
        filename = f"{uuid.uuid4().hex}{ext}"
        filepath = os.path.join(UPLOADS_DIR, filename)
        with open(filepath, "wb") as f:
            content = await image.read()
            f.write(content)
        image_url = f"/uploads/{filename}"
    
    conn = get_db()
    now = datetime.datetime.now().isoformat()
    # Lost items are auto-approved and appear immediately; Found items need admin approval
    status = "approved" if type == "lost" else "pending"
    cursor = conn.cursor()
    cursor.execute(
        "INSERT INTO items (name, category, date, location, description, type, status, user_id, image_url, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (name, category, date, location, description, type, status, x_user_id, image_url, now)
    )
    conn.commit()
    item_id = cursor.lastrowid

    # Broadcast notification to all users about the new post
    reporter = conn.execute("SELECT name FROM users WHERE id = ?", (x_user_id,)).fetchone()
    reporter_name = reporter['name'] if reporter else 'Someone'
    if type == 'lost':
        notif_msg = f"🔴 New Lost Item: {name} — reported by {reporter_name} near {location}. Can you help?"
    else:
        notif_msg = f"🟢 New Found Item submitted: {name} at {location}. Awaiting admin approval."
    all_users = conn.execute("SELECT id FROM users WHERE id != ?", (x_user_id,)).fetchall()
    for u in all_users:
        conn.execute(
            "INSERT INTO qr_notifications (user_id, tag_id, type, message, is_read, created_at) VALUES (?, ?, ?, ?, 0, ?)",
            (u['id'], '', 'item_alert', notif_msg, now)
        )
    conn.commit()
    conn.close()
    msg = "Report submitted" if type == "lost" else "Report submitted and pending admin approval"
    return {"id": item_id, "message": msg}

@app.get("/api/items")
def get_items(type: Optional[str] = None):
    conn = get_db()
    if type:
        items = conn.execute("SELECT items.*, users.name as user_name FROM items JOIN users ON items.user_id = users.id WHERE type = ? AND status IN ('approved', 'posted')", (type,)).fetchall()
    else:
        items = conn.execute("SELECT items.*, users.name as user_name, users.email as user_email FROM items JOIN users ON items.user_id = users.id WHERE status IN ('approved', 'posted')").fetchall()
    conn.close()
    return [dict(item) for item in items]

@app.get("/api/items/my")
def get_my_items(x_user_id: int = Header(None)):
    if not x_user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")
    conn = get_db()
    items = conn.execute("SELECT * FROM items WHERE user_id = ?", (x_user_id,)).fetchall()
    conn.close()
    return [dict(item) for item in items]

@app.post("/api/claims")
async def create_claim(
    item_id: int = Form(...),
    description: str = Form(...),
    x_user_id: int = Header(None),
    image: Optional[UploadFile] = File(None)
):
    if not x_user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")
    
    # Only allow claims on found items
    conn = get_db()
    item = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    if not item:
        conn.close()
        raise HTTPException(status_code=404, detail="Item not found")
    if item["type"] != "found":
        conn.close()
        raise HTTPException(status_code=400, detail="Only found items can be claimed. Lost items cannot be claimed.")
        
    proof_url = None
    if image and image.filename:
        ext = os.path.splitext(image.filename)[1] or ".jpg"
        filename = f"{uuid.uuid4().hex}{ext}"
        filepath = os.path.join(UPLOADS_DIR, filename)
        with open(filepath, "wb") as f:
            content = await image.read()
            f.write(content)
        proof_url = f"/uploads/{filename}"

    now = datetime.datetime.now().isoformat()
    cursor = conn.cursor()
    cursor.execute("INSERT INTO claims (item_id, user_id, description, status, created_at, proof_url) VALUES (?, ?, ?, ?, ?, ?)",
                   (item_id, x_user_id, description, "pending", now, proof_url))
    conn.commit()
    conn.close()
    return {"message": "Claim submitted"}

@app.get("/api/claims/my")
def get_my_claims(x_user_id: int = Header(None)):
    if not x_user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")
    conn = get_db()
    claims = conn.execute("""
        SELECT claims.*, items.name as item_name, items.type as item_type
        FROM claims 
        JOIN items ON claims.item_id = items.id 
        WHERE claims.user_id = ?
    """, (x_user_id,)).fetchall()
    conn.close()
    return [dict(claim) for claim in claims]

@app.get("/api/admin/pending")
def get_pending(x_user_id: int = Header(None)):
    conn = get_db()
    items = conn.execute("SELECT items.*, users.email as reporter_email FROM items JOIN users ON items.user_id = users.id WHERE status = 'pending'").fetchall()
    claims = conn.execute("""
        SELECT claims.*, items.name as item_name, items.category as item_category, 
               items.location as item_location, items.shelf_no as item_shelf_no,
               users.email as claimant_email, users.name as claimant_name 
        FROM claims 
        JOIN items ON claims.item_id = items.id 
        JOIN users ON claims.user_id = users.id 
        WHERE claims.status = 'pending'
    """).fetchall()
    conn.close()
    return {
        "items": [dict(item) for item in items],
        "claims": [dict(claim) for claim in claims]
    }

@app.post("/api/admin/items/{item_id}/status")
def update_item_status(item_id: int, req: StatusUpdateReq, x_user_id: int = Header(None)):
    conn = get_db()
    conn.execute("UPDATE items SET status = ? WHERE id = ?", (req.status, item_id))
    conn.commit()
    conn.close()
    return {"message": "Status updated"}

@app.delete("/api/admin/items/{item_id}")
def delete_item(item_id: int, x_user_id: int = Header(None)):
    """Admin deletes an item permanently."""
    conn = get_db()
    # Get the item to delete its image file too
    item = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    if not item:
        conn.close()
        raise HTTPException(status_code=404, detail="Item not found")
    
    # Delete the image file if it exists
    if item["image_url"]:
        img_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), item["image_url"].lstrip("/"))
        if os.path.exists(img_path):
            os.remove(img_path)
    
    # Delete related claims first, then the item
    conn.execute("DELETE FROM claims WHERE item_id = ?", (item_id,))
    conn.execute("DELETE FROM items WHERE id = ?", (item_id,))
    conn.commit()
    conn.close()
    return {"message": "Item deleted"}

class ShelfAssignReq(BaseModel):
    shelf_no: str

@app.post("/api/admin/items/{item_id}/shelf")
def assign_shelf(item_id: int, req: ShelfAssignReq, x_user_id: int = Header(None)):
    """Admin assigns a shelf number to an item."""
    conn = get_db()
    conn.execute("UPDATE items SET shelf_no = ? WHERE id = ?", (req.shelf_no, item_id))
    conn.commit()
    conn.close()
    return {"message": "Shelf number assigned"}

@app.post("/api/admin/claims/{claim_id}/status")
def update_claim_status(claim_id: int, req: StatusUpdateReq, x_user_id: int = Header(None)):
    conn = get_db()
    conn.execute("UPDATE claims SET status = ? WHERE id = ?", (req.status, claim_id))

    # If approved, archive the found item from public browse and notify claimant with QR info
    if req.status == 'Ready for Pickup':
        claim = conn.execute("""
            SELECT claims.*, items.name as item_name, items.shelf_no, items.category as item_category,
                   items.location as item_location, users.name as claimant_name
            FROM claims JOIN items ON claims.item_id = items.id
            JOIN users ON claims.user_id = users.id
            WHERE claims.id = ?
        """, (claim_id,)).fetchone()
        if claim:
            # Archive the item so it disappears from public browse
            conn.execute("UPDATE items SET status = 'claimed' WHERE id = ?", (claim['item_id'],))
            # Send private notification with QR info to the claimant
            now = datetime.datetime.now().isoformat()
            qr_msg = (f"✅ Your claim for '{claim['item_name']}' has been approved! "
                      f"Shelf: {claim['shelf_no'] or 'N/A'}. "
                      f"Go to My Reports → My Claims → View Pickup QR to collect your item.")
            conn.execute(
                "INSERT INTO qr_notifications (user_id, tag_id, type, message, is_read, created_at) VALUES (?, ?, ?, ?, 0, ?)",
                (claim['user_id'], f"CLAIM-{claim_id}", 'claim_approved', qr_msg, now)
            )

    conn.commit()
    conn.close()
    return {"message": "Status updated"}

@app.get("/api/claims/{claim_id}/qr-data")
def get_claim_qr_data(claim_id: int, x_user_id: int = Header(None)):
    """Get claim details including item info and shelf number for QR code generation."""
    if not x_user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")
    conn = get_db()
    claim = conn.execute("""
        SELECT claims.*, items.name as item_name, items.category as item_category, 
               items.location as item_location, items.description as item_description,
               items.shelf_no as shelf_no, items.date as item_date,
               users.name as claimant_name, users.email as claimant_email
        FROM claims 
        JOIN items ON claims.item_id = items.id 
        JOIN users ON claims.user_id = users.id 
        WHERE claims.id = ?
    """, (claim_id,)).fetchone()
    conn.close()
    if not claim:
        raise HTTPException(status_code=404, detail="Claim not found")
    return dict(claim)

@app.get("/api/admin/users")
def get_users(x_user_id: int = Header(None)):
    conn = get_db()
    users = conn.execute("SELECT id, name, email, role FROM users").fetchall()
    conn.close()
    return [dict(u) for u in users]

# =============================================
# SMART QR TAGS ENDPOINTS
# =============================================

@app.post("/api/qr-tags")
def create_qr_tag(req: QrTagCreateReq, x_user_id: int = Header(None)):
    """Owner creates a new QR tag for their item."""
    if not x_user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")
    conn = get_db()
    tag_id = uuid.uuid4().hex[:8].upper()
    now = datetime.datetime.now().isoformat()
    cursor = conn.cursor()
    cursor.execute(
        "INSERT INTO qr_tags (tag_id, item_name, owner_id, status, created_at) VALUES (?, ?, ?, 'active', ?)",
        (tag_id, req.item_name, x_user_id, now)
    )
    conn.commit()
    conn.close()
    return {"tag_id": tag_id, "item_name": req.item_name, "message": "QR Tag created"}

@app.get("/api/qr-tags/my")
def get_my_qr_tags(x_user_id: int = Header(None)):
    """Owner retrieves all their QR tags."""
    if not x_user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")
    conn = get_db()
    tags = conn.execute("SELECT * FROM qr_tags WHERE owner_id = ? ORDER BY created_at DESC", (x_user_id,)).fetchall()
    conn.close()
    return [dict(t) for t in tags]

@app.delete("/api/qr-tags/{tag_id}")
def delete_qr_tag(tag_id: str, x_user_id: int = Header(None)):
    """Owner deletes/deactivates a QR tag."""
    if not x_user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")
    conn = get_db()
    conn.execute("DELETE FROM qr_tags WHERE tag_id = ? AND owner_id = ?", (tag_id, x_user_id))
    conn.commit()
    conn.close()
    return {"message": "QR Tag deleted"}

@app.get("/api/found/{tag_id}")
def get_found_tag(tag_id: str):
    """Public endpoint: Finder scans QR code and gets limited item info."""
    conn = get_db()
    tag = conn.execute(
        "SELECT qr_tags.*, users.name as owner_name FROM qr_tags JOIN users ON qr_tags.owner_id = users.id WHERE tag_id = ?",
        (tag_id,)
    ).fetchone()
    conn.close()
    if not tag:
        raise HTTPException(status_code=404, detail="Tag not found")
    # Privacy-first: only expose item name and status, NOT owner details
    return {
        "tag_id": tag["tag_id"],
        "item_name": tag["item_name"],
        "status": tag["status"],
        "already_reported": tag["finder_action"] is not None
    }

@app.post("/api/found/{tag_id}/report")
def report_found_tag(tag_id: str, req: QrFinderActionReq):
    """Finder reports they found the item (public endpoint, no auth required)."""
    conn = get_db()
    tag = conn.execute("SELECT * FROM qr_tags WHERE tag_id = ?", (tag_id,)).fetchone()
    if not tag:
        conn.close()
        raise HTTPException(status_code=404, detail="Tag not found")
    
    now = datetime.datetime.now().isoformat()
    
    # Update the tag with finder info
    conn.execute(
        "UPDATE qr_tags SET finder_message = ?, finder_action = ?, found_at = ?, status = 'found' WHERE tag_id = ?",
        (req.message, req.action, now, tag_id)
    )
    
    # Create notification for the owner
    if req.action == "admin_office":
        notif_message = f"Great news! Your {tag['item_name']} has been found and is being taken to the Admin Office."
    else:
        notif_message = f"Someone found your {tag['item_name']} and left a message: \"{req.message}\""
    
    conn.execute(
        "INSERT INTO qr_notifications (user_id, tag_id, type, message, created_at) VALUES (?, ?, 'found', ?, ?)",
        (tag["owner_id"], tag_id, notif_message, now)
    )
    
    # If action is admin_office, also create admin notification (for all admins)
    if req.action == "admin_office":
        admins = conn.execute("SELECT id FROM users WHERE role = 'admin'").fetchall()
        for admin in admins:
            conn.execute(
                "INSERT INTO qr_notifications (user_id, tag_id, type, message, created_at) VALUES (?, ?, 'incoming', ?, ?)",
                (admin["id"], tag_id, f"Incoming item: {tag['item_name']} (QR Tag {tag_id}) is being brought to the Admin Office.", now)
            )
    
    conn.commit()
    conn.close()
    return {"message": "Thank you! The owner has been notified."}

@app.get("/api/notifications")
def get_notifications(x_user_id: int = Header(None)):
    """Get notifications for the logged-in user."""
    if not x_user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")
    conn = get_db()
    notifs = conn.execute(
        "SELECT * FROM qr_notifications WHERE user_id = ? ORDER BY created_at DESC",
        (x_user_id,)
    ).fetchall()
    conn.close()
    return [dict(n) for n in notifs]

@app.post("/api/notifications/{notif_id}/read")
def mark_notification_read(notif_id: int, x_user_id: int = Header(None)):
    """Mark a notification as read."""
    if not x_user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")
    conn = get_db()
    conn.execute("UPDATE qr_notifications SET is_read = 1 WHERE id = ? AND user_id = ?", (notif_id, x_user_id))
    conn.commit()
    conn.close()
    return {"message": "Marked as read"}

@app.get("/api/admin/incoming")
def get_incoming_items(x_user_id: int = Header(None)):
    """Admin: Get all QR-tagged items that are being brought to the office."""
    conn = get_db()
    incoming = conn.execute("""
        SELECT qr_tags.*, users.name as owner_name, users.email as owner_email
        FROM qr_tags
        JOIN users ON qr_tags.owner_id = users.id
        WHERE qr_tags.finder_action = 'admin_office' AND qr_tags.status IN ('found', 'received', 'returned')
        ORDER BY qr_tags.found_at DESC
    """).fetchall()
    conn.close()
    results = []
    for i in incoming:
        d = dict(i)
        d['reported_at'] = d.get('found_at') or d.get('created_at')
        results.append(d)
    return results

@app.post("/api/admin/incoming/{tag_id}/status")
def update_incoming_status(tag_id: str, req: StatusUpdateReq, x_user_id: int = Header(None)):
    """Admin updates the status of an incoming QR-tagged item."""
    conn = get_db()
    tag = conn.execute("SELECT * FROM qr_tags WHERE tag_id = ?", (tag_id,)).fetchone()
    if not tag:
        conn.close()
        raise HTTPException(status_code=404, detail="Tag not found")
    
    now = datetime.datetime.now().isoformat()
    conn.execute("UPDATE qr_tags SET status = ? WHERE tag_id = ?", (req.status, tag_id))
    
    # Notify the owner based on the new status
    if req.status == 'received':
        notif_msg = f"Your {tag['item_name']} has been received at the Admin Office. Please visit to collect it."
        notif_type = 'received'
    elif req.status == 'returned':
        notif_msg = f"Your {tag['item_name']} has been returned. Thank you for using Smart QR Tags!"
        notif_type = 'returned'
    else:
        notif_msg = f"Status update on your {tag['item_name']}: {req.status}"
        notif_type = req.status
    
    conn.execute(
        "INSERT INTO qr_notifications (user_id, tag_id, type, message, created_at) VALUES (?, ?, ?, ?, ?)",
        (tag["owner_id"], tag_id, notif_type, notif_msg, now)
    )
    conn.commit()
    conn.close()
    return {"message": f"Item marked as {req.status}"}

# =============================================
# SEARCH / FILTER ENDPOINT
# =============================================

@app.get("/api/items/search")
def search_items(
    q: Optional[str] = Query(None),
    category: Optional[str] = Query(None),
    type: Optional[str] = Query(None),
    date_from: Optional[str] = Query(None)
):
    """Search and filter active items."""
    conn = get_db()
    sql = "SELECT items.*, users.name as user_name FROM items JOIN users ON items.user_id = users.id WHERE status IN ('approved','posted')"
    params = []
    if q:
        sql += " AND (items.name LIKE ? OR items.description LIKE ? OR items.location LIKE ?)"
        like = f"%{q}%"
        params += [like, like, like]
    if category:
        sql += " AND items.category = ?"
        params.append(category)
    if type:
        sql += " AND items.type = ?"
        params.append(type)
    if date_from:
        sql += " AND items.date >= ?"
        params.append(date_from)
    sql += " ORDER BY items.created_at DESC"
    items = conn.execute(sql, params).fetchall()
    conn.close()
    return [dict(i) for i in items]

# =============================================
# ANALYTICS ENDPOINT
# =============================================

@app.get("/api/admin/analytics")
def get_analytics(x_user_id: int = Header(None)):
    """Calculate recovery rate, avg recovery time, items in storage."""
    conn = get_db()
    total_found = conn.execute("SELECT COUNT(*) as c FROM items WHERE type='found' AND status != 'pending'").fetchone()['c']
    total_recovered = conn.execute("SELECT COUNT(*) as c FROM handovers").fetchone()['c']
    recovery_rate = round((total_recovered / total_found * 100), 1) if total_found > 0 else 0

    # Avg recovery time: time between item created_at and handover handed_at
    rows = conn.execute("""
        SELECT items.created_at as posted, handovers.handed_at as handed
        FROM handovers JOIN items ON handovers.item_id = items.id
    """).fetchall()
    if rows:
        total_hours = 0
        for r in rows:
            try:
                t1 = datetime.datetime.fromisoformat(r['posted'])
                t2 = datetime.datetime.fromisoformat(r['handed'])
                total_hours += (t2 - t1).total_seconds() / 3600
            except: pass
        avg_hours = round(total_hours / len(rows), 1) if rows else 0
    else:
        avg_hours = 0

    # Items in storage: found items that are approved but not yet claimed/handed
    in_storage = conn.execute("SELECT COUNT(*) as c FROM items WHERE type='found' AND status IN ('approved','posted')").fetchone()['c']

    conn.close()
    return {
        "recovery_rate": recovery_rate,
        "avg_recovery_hours": avg_hours,
        "items_in_storage": in_storage,
        "total_found": total_found,
        "total_recovered": total_recovered
    }

# =============================================
# RED ZONE & DONATION MANIFEST
# =============================================

@app.get("/api/admin/redzone")
def get_redzone_items(x_user_id: int = Header(None)):
    """Found items held > 90 days without a claim."""
    conn = get_db()
    cutoff = (datetime.datetime.now() - datetime.timedelta(days=90)).isoformat()
    items = conn.execute("""
        SELECT items.*, users.name as user_name, users.email as user_email
        FROM items JOIN users ON items.user_id = users.id
        WHERE items.type = 'found' AND items.status IN ('approved','posted')
        AND items.created_at <= ?
        ORDER BY items.created_at ASC
    """, (cutoff,)).fetchall()
    conn.close()
    result = []
    for item in items:
        d = dict(item)
        try:
            created = datetime.datetime.fromisoformat(d['created_at'])
            d['days_held'] = (datetime.datetime.now() - created).days
        except:
            d['days_held'] = 0
        result.append(d)
    return result

@app.post("/api/admin/donation-manifest")
def generate_donation_manifest(x_user_id: int = Header(None)):
    """Generate CSV of 90-day+ items and archive them."""
    conn = get_db()
    cutoff = (datetime.datetime.now() - datetime.timedelta(days=90)).isoformat()
    items = conn.execute("""
        SELECT items.*, users.name as user_name
        FROM items JOIN users ON items.user_id = users.id
        WHERE items.type = 'found' AND items.status IN ('approved','posted')
        AND items.created_at <= ?
    """, (cutoff,)).fetchall()

    # Generate CSV
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['Item ID', 'Name', 'Category', 'Location Found', 'Shelf No', 'Date Found', 'Days Held', 'Reporter'])
    ids_to_archive = []
    for item in items:
        d = dict(item)
        try:
            days = (datetime.datetime.now() - datetime.datetime.fromisoformat(d['created_at'])).days
        except:
            days = 0
        writer.writerow([d['id'], d['name'], d['category'], d['location'], d.get('shelf_no',''), d['date'], days, d['user_name']])
        ids_to_archive.append(d['id'])

    # Archive all these items
    for item_id in ids_to_archive:
        conn.execute("UPDATE items SET status = 'archived' WHERE id = ?", (item_id,))
    conn.commit()
    conn.close()

    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=donation_manifest_{datetime.datetime.now().strftime('%Y%m%d')}.csv"}
    )

# =============================================
# HANDOVER ENDPOINT
# =============================================

@app.get("/api/admin/handover-queue")
def get_handover_queue(x_user_id: int = Header(None)):
    """Get claims that are approved (Ready for Pickup) but not yet handed over."""
    conn = get_db()
    claims = conn.execute("""
        SELECT claims.*, items.name as item_name, items.category as item_category,
               items.location as item_location, items.shelf_no as item_shelf_no,
               users.name as claimant_name, users.email as claimant_email
        FROM claims
        JOIN items ON claims.item_id = items.id
        JOIN users ON claims.user_id = users.id
        WHERE claims.status = 'Ready for Pickup'
        ORDER BY claims.created_at DESC
    """).fetchall()
    conn.close()
    return [dict(c) for c in claims]

@app.post("/api/admin/handover/{claim_id}")
def record_handover(claim_id: int, x_user_id: int = Header(None)):
    """Mark an item as collected/handed over."""
    conn = get_db()
    claim = conn.execute("SELECT * FROM claims WHERE id = ?", (claim_id,)).fetchone()
    if not claim:
        conn.close()
        raise HTTPException(status_code=404, detail="Claim not found")
    now = datetime.datetime.now().isoformat()
    conn.execute(
        "INSERT INTO handovers (item_id, claim_id, user_id, handed_at) VALUES (?, ?, ?, ?)",
        (claim['item_id'], claim_id, claim['user_id'], now)
    )
    conn.execute("UPDATE claims SET status = 'Handed Over' WHERE id = ?", (claim_id,))
    conn.execute("UPDATE items SET status = 'returned' WHERE id = ?", (claim['item_id'],))
    # Notify user
    item = conn.execute("SELECT name FROM items WHERE id = ?", (claim['item_id'],)).fetchone()
    item_name = item['name'] if item else 'your item'
    conn.execute(
        "INSERT INTO qr_notifications (user_id, tag_id, type, message, is_read, created_at) VALUES (?, ?, ?, ?, 0, ?)",
        (claim['user_id'], f"CLAIM-{claim_id}", 'handed_over', f"🎉 '{item_name}' has been handed over to you. Thank you for using Lost & Found!", now)
    )
    conn.commit()
    conn.close()
    return {"message": "Item marked as handed over"}

# Serve uploaded images
app.mount("/uploads", StaticFiles(directory=UPLOADS_DIR), name="uploads")

# Serve static files last so API routes take precedence
app.mount("/", StaticFiles(directory=".", html=True), name="static")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8000)
