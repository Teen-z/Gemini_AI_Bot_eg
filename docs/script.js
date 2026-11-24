// เปลี่ยน URL ด้านล่างนี้เป็นลิงก์ Backend Server ของคุณ (เช่น Render / Railway / Koyeb)
const API_BASE_URL = "https://gemini-ai-bot-eg.onrender.com";

const form = document.getElementById("chatForm");
const input = document.getElementById("messageInput");
const chatArea = document.getElementById("chatArea");
const sendButton = document.getElementById("sendButton");
const welcome = document.getElementById("welcome");
const newChatBtn = document.getElementById("newChatBtn");

// ตั้งค่า Marked.js สำหรับจัดรูปแบบข้อความ
if (window.marked) {
    marked.setOptions({
        breaks: true,
        gfm: true
    });
}

// สร้าง Session ID ประจำแท็บเบราว์เซอร์
function getOrCreateSessionId(forceNew = false) {
    let id = sessionStorage.getItem("chat_session_id");
    if (!id || forceNew) {
        id = (window.crypto && crypto.randomUUID)
            ? crypto.randomUUID()
            : "sess_" + Date.now() + "_" + Math.random().toString(36).substring(2, 9);
        sessionStorage.setItem("chat_session_id", id);
    }
    return id;
}

let sessionId = getOrCreateSessionId();

// แปลงข้อความ Markdown เป็น HTML อย่างปลอดภัย และเพิ่มปุ่ม Copy ให้กับกล่องโค้ด
function renderMarkdownContent(container, rawText) {
    if (window.marked && window.DOMPurify) {
        const parsedHtml = marked.parse(rawText);
        container.innerHTML = DOMPurify.sanitize(parsedHtml);
    } else {
        container.textContent = rawText;
    }

    // ตกแต่งกล่องโค้ด <pre><code> ให้มีแถบด้านบนและปุ่มคัดลอกแบบ ChatGPT
    container.querySelectorAll("pre").forEach(pre => {
        const codeEl = pre.querySelector("code");
        if (!codeEl) return;

        // ดึงชื่อภาษาจาก class เช่น language-python
        let lang = "code";
        codeEl.classList.forEach(cls => {
            if (cls.startsWith("language-")) {
                lang = cls.replace("language-", "");
            }
        });

        const wrapper = document.createElement("div");
        wrapper.className = "code-block-wrapper";

        const header = document.createElement("div");
        header.className = "code-block-header";

        const langSpan = document.createElement("span");
        langSpan.textContent = lang;

        const copyBtn = document.createElement("button");
        copyBtn.type = "button";
        copyBtn.className = "copy-code-btn";
        copyBtn.textContent = "คัดลอกโค้ด";
        copyBtn.addEventListener("click", () => {
            navigator.clipboard.writeText(codeEl.innerText);
            copyBtn.textContent = "✓ คัดลอกแล้ว";
            setTimeout(() => {
                copyBtn.textContent = "คัดลอกโค้ด";
            }, 2000);
        });

        header.appendChild(langSpan);
        header.appendChild(copyBtn);

        pre.parentNode.insertBefore(wrapper, pre);
        wrapper.appendChild(header);
        wrapper.appendChild(pre);
    });
}

function addMessage(text, type, isLoading = false) {
    const row = document.createElement("div");
    row.className = "message-row " + (type === "user" ? "user-row" : "ai-row");

    if (type === "ai") {
        const avatar = document.createElement("div");
        avatar.className = "ai-avatar";
        avatar.textContent = "✦";
        row.appendChild(avatar);
    }

    const bubble = document.createElement("div");
    bubble.className = "chat-bubble " + (type === "user" ? "user-bubble" : "ai-bubble");

    if (type === "ai") {
        const header = document.createElement("div");
        header.className = "ai-bubble-header";

        const label = document.createElement("span");
        label.className = "ai-label";
        label.textContent = "AI Assistant";
        header.appendChild(label);

        if (!isLoading) {
            const copyMsgBtn = document.createElement("button");
            copyMsgBtn.type = "button";
            copyMsgBtn.className = "copy-msg-btn";
            copyMsgBtn.textContent = "คัดลอก";
            copyMsgBtn.addEventListener("click", () => {
                navigator.clipboard.writeText(text);
                copyMsgBtn.textContent = "✓ คัดลอกแล้ว";
                setTimeout(() => {
                    copyMsgBtn.textContent = "คัดลอก";
                }, 2000);
            });
            header.appendChild(copyMsgBtn);
        }

        bubble.appendChild(header);
    }

    const content = document.createElement("div");
    content.className = "message-content" + (isLoading ? " loading-dots" : "");

    if (type === "user" || isLoading) {
        content.textContent = text;
    } else {
        renderMarkdownContent(content, text);
    }

    bubble.appendChild(content);
    row.appendChild(bubble);
    chatArea.appendChild(row);

    window.scrollTo({
        top: document.body.scrollHeight,
        behavior: "smooth"
    });

    return row;
}

async function sendMessage(text) {
    text = text.trim();
    if (!text || sendButton.disabled) return;

    welcome.style.display = "none";
    addMessage(text, "user");

    input.value = "";
    input.style.height = "auto";
    sendButton.disabled = true;

    const loadingRow = addMessage("กำลังคิดคำตอบ...", "ai", true);
    const contentDiv = loadingRow.querySelector(".message-content");
    const headerDiv = loadingRow.querySelector(".ai-bubble-header");

    try {
        const response = await fetch(`${API_BASE_URL}/api/chat`, {
            method: "POST",
            headers: {
                "Content-Type": "application/json"
            },
            body: JSON.stringify({
                message: text,
                session_id: sessionId
            })
        });

        const data = await response.json();

        if (!response.ok) {
            throw new Error(data.detail || "เกิดข้อผิดพลาด");
        }

        contentDiv.classList.remove("loading-dots");
        renderMarkdownContent(contentDiv, data.answer);

        // เพิ่มปุ่มคัดลอกคำตอบเมื่อโหลดเสร็จ
        const copyMsgBtn = document.createElement("button");
        copyMsgBtn.type = "button";
        copyMsgBtn.className = "copy-msg-btn";
        copyMsgBtn.textContent = "คัดลอก";
        copyMsgBtn.addEventListener("click", () => {
            navigator.clipboard.writeText(data.answer);
            copyMsgBtn.textContent = "✓ คัดลอกแล้ว";
            setTimeout(() => {
                copyMsgBtn.textContent = "คัดลอก";
            }, 2000);
        });
        headerDiv.appendChild(copyMsgBtn);

    } catch (error) {
        contentDiv.classList.remove("loading-dots");
        contentDiv.textContent = "ขออภัย: " + error.message;
    } finally {
        sendButton.disabled = false;
        input.focus();
        window.scrollTo({
            top: document.body.scrollHeight,
            behavior: "smooth"
        });
    }
}

form.addEventListener("submit", function(event) {
    event.preventDefault();
    sendMessage(input.value);
});

input.addEventListener("input", function() {
    this.style.height = "auto";
    this.style.height = Math.min(this.scrollHeight, 160) + "px";
});

input.addEventListener("keydown", function(event) {
    if (event.key === "Enter" && !event.shiftKey) {
        event.preventDefault();
        form.requestSubmit();
    }
});

document.querySelectorAll(".suggestion").forEach(button => {
    button.addEventListener("click", function() {
        sendMessage(this.dataset.question);
    });
});

if (newChatBtn) {
    newChatBtn.addEventListener("click", () => {
        chatArea.innerHTML = "";
        welcome.style.display = "block";
        sessionId = getOrCreateSessionId(true);
        input.focus();
    });
}