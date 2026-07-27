# Helper to build WhatsApp Interactive Payloads

def build_quick_reply(to_phone: str, body_text: str, buttons: list) -> dict:
    """
    Creates Quick Reply Buttons (Max 3 buttons allowed by WhatsApp)
    buttons format: [("YES_ID", "Yes"), ("NO_ID", "No")]
    """
    button_objects = [
        {
            "type": "reply",
            "reply": {"id": btn_id, "title": title[:20]} # WhatsApp 20 char limit
        }
        for btn_id, title in buttons
    ]
    
    return {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to_phone,
        "type": "interactive",
        "interactive": {
            "type": "button",
            "body": {"text": body_text},
            "action": {"buttons": button_objects}
        }
    }

def build_list_menu(to_phone: str, body_text: str, button_text: str, sections: list) -> dict:
    """
    Creates a Dropdown List Menu (Up to 10 options)
    """
    return {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to_phone,
        "type": "interactive",
        "interactive": {
            "type": "list",
            "body": {"text": body_text},
            "action": {
                "button": button_text[:20],
                "sections": sections
            }
        }
    }