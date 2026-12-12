import os
import sys
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.main import app
from app.services.firestore_service import firestore_service

client = TestClient(app)


def test_admin_login_success():
    response = client.post(
        "/api/auth/admin-login",
        json={"email": "admin@annauniv.edu", "passcode": "admin123"}
    )
    assert response.status_code == 200
    data = response.json()
    assert data["role"] == "admin"
    assert data["token"].startswith("admin_")
    assert data["user"]["role"] == "admin"


def test_admin_login_failure():
    response = client.post(
        "/api/auth/admin-login",
        json={"email": "admin@annauniv.edu", "passcode": "wrong_password"}
    )
    assert response.status_code == 401


def test_student_cannot_upload_predefined_textbook():
    # Student headers with mock student token
    student_headers = {"Authorization": "Bearer mock_student_token_123"}
    
    files = {"file": ("test_textbook.md", "# Unit 1: Network Protocols\n\nContent here.", "text/markdown")}
    data = {
        "category": "distributed",
        "source_type": "primary_textbook",
        "book_title": "Unauthorized Textbook",
    }
    
    response = client.post("/api/documents", headers=student_headers, files=files, data=data)
    assert response.status_code == 403
    assert "Only administrators" in response.json()["detail"]


def test_admin_can_upload_predefined_textbook():
    admin_headers = {"Authorization": "Bearer admin_session_auth_token"}
    
    files = {"file": ("anna_curriculum_cn.md", "# Chapter 1: Physical Layer\n\nTransmission media details.", "text/markdown")}
    data = {
        "category": "distributed",
        "source_type": "primary_textbook",
        "book_title": "Anna Univ Official Computer Networks",
    }
    
    response = client.post("/api/documents", headers=admin_headers, files=files, data=data)
    assert response.status_code == 201
    doc_data = response.json()
    assert doc_data["source_type"] == "primary_textbook"
    assert doc_data["owner_id"] == "system"
    assert doc_data["filename"] == "Anna Univ Official Computer Networks"
    
    # Verify that a regular student can see this predefined textbook in their list
    student_headers = {"Authorization": "Bearer mock_student_token_123"}
    list_res = client.get("/api/documents", headers=student_headers)
    assert list_res.status_code == 200
    docs = list_res.json()
    matching = [d for d in docs if d["document_id"] == doc_data["document_id"]]
    assert len(matching) == 1
    assert matching[0]["source_type"] == "primary_textbook"


def test_student_personal_document_isolation():
    # Student A uploads a personal document
    student_a_headers = {"Authorization": "Bearer student_a_token"}
    files = {"file": ("student_a_notes.md", "# Student A Private Notes\nPersonal study notes.", "text/markdown")}
    data = {
        "category": "distributed",
        "source_type": "student_document",
    }
    res_a = client.post("/api/documents", headers=student_a_headers, files=files, data=data)
    assert res_a.status_code == 201
    doc_a = res_a.json()
    assert doc_a["source_type"] == "student_document"
    
    # Student A can see their own document
    list_a = client.get("/api/documents", headers=student_a_headers).json()
    assert any(d["document_id"] == doc_a["document_id"] for d in list_a)
    
    # Student B CANNOT see Student A's document
    student_b_headers = {"Authorization": "Bearer student_b_token"}
    list_b = client.get("/api/documents", headers=student_b_headers).json()
    assert not any(d["document_id"] == doc_a["document_id"] for d in list_b)
    
    # Student B CANNOT delete Student A's document
    del_res = client.delete(f"/api/documents/{doc_a['document_id']}", headers=student_b_headers)
    assert del_res.status_code == 403
    
    # Student A CAN delete their own document
    del_res_a = client.delete(f"/api/documents/{doc_a['document_id']}", headers=student_a_headers)
    assert del_res_a.status_code == 200


def test_student_cannot_add_subject():
    student_headers = {"Authorization": "Bearer student_user_token"}
    payload = {
        "code": "CS3001",
        "name": "UI/UX Design",
        "department": "CSE",
        "semester": 6,
    }
    res = client.post("/api/subjects", headers=student_headers, json=payload)
    assert res.status_code == 403
    assert "Only administrators" in res.json()["detail"]


def test_admin_can_add_subject():
    admin_headers = {"Authorization": "Bearer admin_session_auth_token"}
    payload_uiux = {
        "code": "CS3001",
        "name": "UI/UX Design",
        "department": "CSE",
        "semester": 6,
        "description": "User experience principles, design systems, and usability heuristics.",
    }
    res_uiux = client.post("/api/subjects", headers=admin_headers, json=payload_uiux)
    assert res_uiux.status_code == 201
    assert res_uiux.json()["code"] == "CS3001"
    assert res_uiux.json()["name"] == "UI/UX Design"

    payload_bda = {
        "code": "CCS334",
        "name": "Big Data Analytics (BDA)",
        "department": "IT",
        "semester": 7,
        "description": "Hadoop ecosystem, Spark processing, and MapReduce analytics.",
    }
    res_bda = client.post("/api/subjects", headers=admin_headers, json=payload_bda)
    assert res_bda.status_code == 201
    assert res_bda.json()["name"] == "Big Data Analytics (BDA)"

    # Student can view both added subjects
    student_headers = {"Authorization": "Bearer student_user_token"}
    res_list = client.get("/api/subjects", headers=student_headers)
    assert res_list.status_code == 200
    subject_names = [s["name"] for s in res_list.json()]
    assert "UI/UX Design" in subject_names
    assert "Big Data Analytics (BDA)" in subject_names


def test_client_pdf_upload_rate_limit_and_small_book_size():
    from unittest.mock import AsyncMock, patch

    rate_limit_headers = {"Authorization": "Bearer client_rate_limit_token"}
    sample_pdf = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF"

    with patch("app.routers.documents.indexing_service.index_child_chunks", new_callable=AsyncMock, return_value=1):
        # 1. Verify /api/documents/limits initial state
        lim_res = client.get("/api/documents/limits", headers=rate_limit_headers)
        assert lim_res.status_code == 200
        assert lim_res.json()["maxClientPdfUploads"] == 2

        # 2. First PDF succeeds
        res1 = client.post(
            "/api/documents",
            headers=rate_limit_headers,
            files={"file": ("small_book_1.pdf", sample_pdf, "application/pdf")},
            data={"category": "distributed", "source_type": "student_document"},
        )
        assert res1.status_code == 201
        doc1_id = res1.json()["document_id"]

        # 3. Second PDF succeeds
        res2 = client.post(
            "/api/documents",
            headers=rate_limit_headers,
            files={"file": ("small_book_2.pdf", sample_pdf, "application/pdf")},
            data={"category": "distributed", "source_type": "student_document"},
        )
        assert res2.status_code == 201
        doc2_id = res2.json()["document_id"]

        # 4. Third PDF hits client rate limit (HTTP 429)
        res3 = client.post(
            "/api/documents",
            headers=rate_limit_headers,
            files={"file": ("small_book_3.pdf", sample_pdf, "application/pdf")},
            data={"category": "distributed", "source_type": "student_document"},
        )
        assert res3.status_code == 429
        assert "maximum of 2 PDF" in res3.json()["detail"]

        # 5. Deleting one PDF frees a slot
        del_res = client.delete(f"/api/documents/{doc1_id}", headers=rate_limit_headers)
        assert del_res.status_code == 200

        # 6. Manual Small Book Size Limit enforcement (HTTP 413 when exceeding custom 0.1 MB limit)
        oversized_pdf = b"%PDF-1.4\n" + (b"A" * (200 * 1024))  # ~200 KB > 0.1 MB
        res_oversize = client.post(
            "/api/documents",
            headers=rate_limit_headers,
            files={"file": ("too_large_book.pdf", oversized_pdf, "application/pdf")},
            data={
                "category": "distributed",
                "source_type": "student_document",
                "small_book_size_mb": "0.1",
            },
        )
        assert res_oversize.status_code == 413
        assert "exceeds the configured limit of 0.1 MB" in res_oversize.json()["detail"]

        # 7. Manually increasing Small Book size limit (e.g. 1 MB) allows the 200 KB upload
        res_allowed = client.post(
            "/api/documents",
            headers=rate_limit_headers,
            files={"file": ("accepted_small_book.pdf", oversized_pdf, "application/pdf")},
            data={
                "category": "distributed",
                "source_type": "student_document",
                "small_book_size_mb": "1.0",
            },
        )
        assert res_allowed.status_code == 201
        doc3_id = res_allowed.json()["document_id"]

        # Cleanup
        client.delete(f"/api/documents/{doc2_id}", headers=rate_limit_headers)
        client.delete(f"/api/documents/{doc3_id}", headers=rate_limit_headers)


def test_student_login_requires_signup_and_valid_password():
    import uuid

    unique_email = f"student_{uuid.uuid4().hex[:8]}@annauniv.edu"

    # 1. Unregistered random user login MUST fail with 401
    unreg_res = client.post(
        "/api/auth/login",
        json={"email": unique_email, "password": "random_password_123"},
    )
    assert unreg_res.status_code == 401
    assert "sign up" in unreg_res.json()["detail"].lower()

    # 2. Register via /api/auth/register succeeds
    reg_res = client.post(
        "/api/auth/register",
        json={
            "display_name": "Priya Nair",
            "email": unique_email,
            "password": "secure_password_99",
        },
    )
    assert reg_res.status_code == 201
    reg_data = reg_res.json()
    assert reg_data["token"].startswith("usr_")
    assert reg_data["user"]["email"] == unique_email

    # 3. Duplicate email registration MUST fail with 409
    dup_res = client.post(
        "/api/auth/register",
        json={
            "display_name": "Priya Nair",
            "email": unique_email,
            "password": "secure_password_99",
        },
    )
    assert dup_res.status_code == 409

    # 4. Login with wrong password MUST fail with 401
    bad_pw_res = client.post(
        "/api/auth/login",
        json={"email": unique_email, "password": "wrong_password"},
    )
    assert bad_pw_res.status_code == 401

    # 5. Login with registered credentials succeeds and /api/auth/me resolves the profile
    ok_res = client.post(
        "/api/auth/login",
        json={"email": unique_email, "password": "secure_password_99"},
    )
    assert ok_res.status_code == 200
    token = ok_res.json()["token"]

    me_res = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me_res.status_code == 200
    assert me_res.json()["email"] == unique_email
    assert me_res.json()["display_name"] == "Priya Nair"
