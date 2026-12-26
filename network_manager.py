import json
import os
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import messagebox, ttk
import winreg

import pystray
from PIL import Image, ImageDraw

APP_DATA_DIR = os.path.join(
    os.environ.get("APPDATA", os.path.expanduser("~")),
    "NetworkManager",
)
CONFIG_FILE = os.path.join(APP_DATA_DIR, "ip_profiles.json")
LEGACY_CONFIG_FILE = os.path.join(
    os.path.dirname(os.path.abspath(sys.argv[0] if getattr(sys, "frozen", False) else __file__)),
    "ip_profiles.json",
)
PACKAGED_CONFIG_FILE = os.path.join(
    getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))),
    "ip_profiles.json",
)
WIFI_POLL_INTERVAL_MS = 5000
STARTUP_REGISTRY_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
STARTUP_VALUE_NAME = "NetworkManager"


def run_hidden(command, **kwargs):
  """Run a Windows command without opening a console window."""
  kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
  return subprocess.run(command, **kwargs)


def is_startup_enabled():
  try:
    with winreg.OpenKey(
        winreg.HKEY_CURRENT_USER, STARTUP_REGISTRY_KEY, 0, winreg.KEY_READ
    ) as key:
      winreg.QueryValueEx(key, STARTUP_VALUE_NAME)
      return True
  except FileNotFoundError:
    return False


def set_startup_enabled(enabled):
  if enabled:
    if getattr(sys, "frozen", False):
      command = [sys.executable, "--minimized"]
    else:
      pythonw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
      if not os.path.isfile(pythonw):
        raise FileNotFoundError(
            "ไม่พบ pythonw.exe สำหรับเริ่มโปรแกรมโดยไม่แสดงหน้าต่าง"
        )
      command = [pythonw, os.path.abspath(__file__), "--minimized"]
    command_line = subprocess.list2cmdline(command)
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, STARTUP_REGISTRY_KEY) as key:
      winreg.SetValueEx(
          key, STARTUP_VALUE_NAME, 0, winreg.REG_SZ, command_line
      )
  else:
    try:
      with winreg.OpenKey(
          winreg.HKEY_CURRENT_USER,
          STARTUP_REGISTRY_KEY,
          0,
          winreg.KEY_SET_VALUE,
      ) as key:
        winreg.DeleteValue(key, STARTUP_VALUE_NAME)
    except FileNotFoundError:
      pass


def get_network_adapters_info():
  """ดึงรายชื่อ Network Adapters พร้อมข้อมูล IP, Subnet, Gateway และ DNS ปัจจุบัน"""
  adapters_data = {}
  try:
    result = run_hidden(
        ["netsh", "interface", "show", "interface"],
        capture_output=True,
        text=True,
        encoding="cp874",
    )
    lines = result.stdout.splitlines()
    adapter_names = []
    for line in lines:
      parts = line.strip().split()
      if len(parts) >= 4:
        if parts[0] in ["Enabled", "Disabled"]:
          if parts[1] in ["Connected", "Disconnected"]:
            adapter_name = " ".join(parts[3:])
            adapter_names.append(adapter_name)

    for name in adapter_names:
      ip_info = {
          "ip": "",
          "mask": "255.255.255.0",
          "gw": "",
          "is_dhcp": False,
          "dns1": "",
          "dns2": "",
          "is_dhcp_dns": False,
      }

      # 1. ดึง IP และ Gateway
      res_ip = run_hidden(
          ["netsh", "interface", "ipv4", "show", "addresses", name],
          capture_output=True,
          text=True,
          encoding="cp874",
      )
      ip_lines = res_ip.stdout.splitlines()
      for iline in ip_lines:
        if "DHCP" in iline and ("Yes" in iline or "เปิดใช้งาน" in iline):
          ip_info["is_dhcp"] = True
        elif "IP Address" in iline or "ที่อยู่ IP" in iline:
          vals = iline.split(":")
          if len(vals) > 1:
            ip_info["ip"] = vals[1].strip()
        elif "Default Gateway" in iline or "เกตเวย์" in iline:
          vals = iline.split(":")
          if len(vals) > 1:
            ip_info["gw"] = vals[1].strip()

      # 2. ดึงข้อมูล DNS
      res_dns = run_hidden(
          ["netsh", "interface", "ipv4", "show", "dnsservers", name],
          capture_output=True,
          text=True,
          encoding="cp874",
      )
      dns_lines = res_dns.stdout.splitlines()
      dns_list = []
      for dline in dns_lines:
        if "DHCP" in dline and (
            "ใช่" in dline or "Yes" in dline or "configured through DHCP" in dline
        ):
          ip_info["is_dhcp_dns"] = True

        words = dline.strip().replace(":", " ").split()
        for w in words:
          if w.count(".") == 3:
            parts_ip = w.split(".")
            if len(parts_ip) == 4 and all(p.isdigit() for p in parts_ip):
              if w not in dns_list:
                dns_list.append(w)

      if dns_list:
        if len(dns_list) >= 1:
          ip_info["dns1"] = dns_list[0]
        if len(dns_list) >= 2:
          ip_info["dns2"] = dns_list[1]

      adapters_data[name] = ip_info
  except Exception:
    pass

  if not adapters_data:
    adapters_data = {
        "Ethernet": {
            "ip": "",
            "mask": "255.255.255.0",
            "gw": "",
            "is_dhcp": True,
            "dns1": "",
            "dns2": "",
            "is_dhcp_dns": True,
        }
    }
  return adapters_data


def apply_network_settings(
    adapter, is_auto_ip, ip, mask, gw, is_auto_dns, dns1, dns2
):
  try:
    if not adapter:
      return False, "กรุณาเลือก Network Adapter"

    if is_auto_ip:
      cmd_ip = [
          "netsh", "interface", "ipv4", "set", "address",
          f"name={adapter}", "source=dhcp",
      ]
    else:
      if not all([ip, mask, gw]):
        return False, "กรุณากรอก IP Address, Subnet Mask และ Gateway ให้ครบถ้วน"
      cmd_ip = [
          "netsh", "interface", "ipv4", "set", "address",
          f"name={adapter}", "static", ip, mask, gw,
      ]

    res_ip = run_hidden(
        cmd_ip, capture_output=True, text=True, encoding="cp874"
    )
    if res_ip.returncode != 0:
      error_msg = res_ip.stderr.strip() or res_ip.stdout.strip()
      return False, f"Windows แจ้งข้อผิดพลาด:\n{error_msg}"

    if is_auto_dns:
      dns_commands = [[
          "netsh", "interface", "ipv4", "set", "dnsservers",
          f"name={adapter}", "source=dhcp",
      ]]
    else:
      dns_commands = []
      if dns1:
        dns_commands.append([
            "netsh", "interface", "ipv4", "set", "dnsservers",
            f"name={adapter}", "static", dns1, "primary",
        ])
      if dns2:
        dns_commands.append([
            "netsh", "interface", "ipv4", "add", "dnsservers",
            f"name={adapter}", dns2, "index=2",
        ])

    for command in dns_commands:
      result = run_hidden(
          command, capture_output=True, text=True, encoding="cp874"
      )
      if result.returncode != 0:
        error_msg = result.stderr.strip() or result.stdout.strip()
        return False, f"Windows แจ้งข้อผิดพลาด:\n{error_msg}"

    return True, "เปลี่ยนการตั้งค่าเครือข่ายสำเร็จแล้ว!"
  except Exception as e:
    return False, str(e)


def get_connected_wifi_ssid():
  """Return the connected Wi-Fi SSID, or an empty string when disconnected."""
  result = run_hidden(
      ["netsh", "wlan", "show", "interfaces"],
      capture_output=True,
      text=True,
      encoding="cp874",
      errors="replace",
      timeout=10,
  )
  if result.returncode != 0:
    error_msg = result.stderr.strip() or result.stdout.strip()
    raise RuntimeError(error_msg or "ไม่สามารถตรวจสอบสถานะ Wi-Fi ได้")

  for line in result.stdout.splitlines():
    key, separator, value = line.partition(":")
    if separator and key.strip().casefold() == "ssid":
      ssid = value.strip()
      if ssid:
        return ssid
  return ""


def add_context_menu(entry):
  menu = tk.Menu(entry, tearoff=0)
  menu.add_command(
      label="ตัด (Cut)", command=lambda: entry.event_generate("<<Cut>>")
  )
  menu.add_command(
      label="คัดลอก (Copy)", command=lambda: entry.event_generate("<<Copy>>")
  )
  menu.add_command(
      label="วาง (Paste)", command=lambda: entry.event_generate("<<Paste>>")
  )
  menu.add_separator()
  menu.add_command(
      label="เลือกทั้งหมด (Select All)",
      command=lambda: entry.select_range(0, tk.END),
  )

  def show_menu(event):
    menu.tk_popup(event.x_root, event.y_root)

  entry.bind("<Button-3>", show_menu)


class NetworkManagerApp:

  def __init__(self, root):
    self.root = root
    self.root.title("Advanced Network & IP Profile Manager")
    self.root.geometry("620x630")

    self.profiles = self.load_profiles()
    self.adapters_info = get_network_adapters_info()
    self.adapters = list(self.adapters_info.keys())
    self.connected_ssid = None
    self.last_applied_profile = None
    self.tray_icon = None
    try:
      startup_enabled = is_startup_enabled()
    except OSError as error:
      startup_enabled = False
      messagebox.showerror(
          "อ่านการตั้งค่าไม่สำเร็จ",
          f"ไม่สามารถตรวจสอบการเริ่มโปรแกรมพร้อม Windows ได้: {error}",
      )

    self.create_widgets()
    self.startup_var.set(startup_enabled)
    self.root.protocol("WM_DELETE_WINDOW", self.hide_to_tray)
    self.start_tray_icon()
    self.check_wifi_connection()

  def load_profiles(self):
    profile_file = CONFIG_FILE
    if not os.path.exists(profile_file):
      if os.path.exists(LEGACY_CONFIG_FILE):
        profile_file = LEGACY_CONFIG_FILE
      elif os.path.exists(PACKAGED_CONFIG_FILE):
        profile_file = PACKAGED_CONFIG_FILE
    if os.path.exists(profile_file):
      try:
        with open(profile_file, "r", encoding="utf-8") as f:
          return json.load(f)
      except (OSError, json.JSONDecodeError) as error:
        messagebox.showerror("Error", f"ไม่สามารถอ่านไฟล์โปรไฟล์ได้: {error}")
    return {}

  def save_profiles(self):
    try:
      os.makedirs(APP_DATA_DIR, exist_ok=True)
      with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(self.profiles, f, ensure_ascii=False, indent=2)
      self.last_applied_profile = None
    except Exception as e:
      messagebox.showerror("Error", f"ไม่สามารถบันทึก Config ได้: {e}")

  def create_widgets(self):
    tk.Label(
        self.root,
        text=(
            "ระบบจัดการและสลับโปรไฟล์ IP (ดึงข้อมูล IP และ DNS จาก Adapter"
            " อัตโนมัติ)"
        ),
        font=("Arial", 12, "bold"),
    ).pack(pady=10)

    frame_top = ttk.LabelFrame(
        self.root, text=" เลือกโปรไฟล์ / หัวข้อ IP ที่บันทึกไว้ ", padding=8
    )
    frame_top.pack(fill="x", padx=15, pady=5)

    tk.Label(frame_top, text="เลือกโปรไฟล์:").grid(
        row=0, column=0, sticky="w", padx=5
    )
    self.profile_combo = ttk.Combobox(
        frame_top, values=list(self.profiles.keys()), width=28, state="readonly"
    )
    self.profile_combo.grid(row=0, column=1, padx=5)
    self.profile_combo.bind("<<ComboboxSelected>>", self.on_profile_select)

    tk.Button(
        frame_top,
        text="🔄 สแกน Adapters & ดึงค่า",
        command=self.scan_adapters,
        bg="#3498db",
        fg="white",
    ).grid(row=0, column=2, padx=10)

    frame_form = ttk.LabelFrame(
        self.root, text=" รายละเอียดการตั้งค่า ", padding=12
    )
    frame_form.pack(fill="both", expand=True, padx=15, pady=8)

    tk.Label(frame_form, text="ชื่อโปรไฟล์ (หัวข้อ):").grid(
        row=0, column=0, sticky="w", pady=4
    )
    self.ent_pro_name = tk.Entry(frame_form, width=32)
    self.ent_pro_name.grid(row=0, column=1, sticky="w", pady=4)
    add_context_menu(self.ent_pro_name)

    tk.Label(frame_form, text="Wi-Fi SSID (สลับอัตโนมัติ):").grid(
        row=1, column=0, sticky="w", pady=4
    )
    self.ent_ssid = tk.Entry(frame_form, width=32)
    self.ent_ssid.grid(row=1, column=1, sticky="w", pady=4)
    add_context_menu(self.ent_ssid)

    tk.Label(frame_form, text="Network Adapter:").grid(
        row=2, column=0, sticky="w", pady=4
    )
    self.adapter_combo = ttk.Combobox(
        frame_form, values=self.adapters, width=30, state="readonly"
    )
    self.adapter_combo.grid(row=2, column=1, sticky="w", pady=4)
    self.adapter_combo.bind(
        "<<ComboboxSelected>>", self.on_adapter_select_from_dropdown
    )

    self.auto_ip_var = tk.BooleanVar(value=False)
    self.chk_auto_ip = ttk.Checkbutton(
        frame_form,
        text="ใช้ IP แบบอัตโนมัติ (DHCP)",
        variable=self.auto_ip_var,
        command=self.toggle_ip_mode,
    )
    self.chk_auto_ip.grid(
        row=3, column=0, columnspan=2, sticky="w", pady=(6, 2)
    )

    tk.Label(frame_form, text="IP Address:").grid(
        row=4, column=0, sticky="w", pady=2
    )
    self.ent_ip = tk.Entry(frame_form, width=32)
    self.ent_ip.grid(row=4, column=1, sticky="w", pady=2)
    add_context_menu(self.ent_ip)

    tk.Label(frame_form, text="Subnet Mask:").grid(
        row=5, column=0, sticky="w", pady=2
    )
    self.ent_mask = tk.Entry(frame_form, width=32)
    self.ent_mask.grid(row=5, column=1, sticky="w", pady=2)
    add_context_menu(self.ent_mask)

    tk.Label(frame_form, text="Default Gateway:").grid(
        row=6, column=0, sticky="w", pady=2
    )
    self.ent_gw = tk.Entry(frame_form, width=32)
    self.ent_gw.grid(row=6, column=1, sticky="w", pady=2)
    add_context_menu(self.ent_gw)

    self.auto_dns_var = tk.BooleanVar(value=False)
    self.chk_auto_dns = ttk.Checkbutton(
        frame_form,
        text="ใช้ DNS แบบอัตโนมัติ (DHCP)",
        variable=self.auto_dns_var,
        command=self.toggle_dns_mode,
    )
    self.chk_auto_dns.grid(
        row=7, column=0, columnspan=2, sticky="w", pady=(10, 2)
    )

    tk.Label(frame_form, text="Preferred DNS:").grid(
        row=8, column=0, sticky="w", pady=2
    )
    self.ent_dns1 = tk.Entry(frame_form, width=32)
    self.ent_dns1.grid(row=8, column=1, sticky="w", pady=2)
    add_context_menu(self.ent_dns1)

    tk.Label(frame_form, text="Alternate DNS:").grid(
        row=9, column=0, sticky="w", pady=2
    )
    self.ent_dns2 = tk.Entry(frame_form, width=32)
    self.ent_dns2.grid(row=9, column=1, sticky="w", pady=2)
    add_context_menu(self.ent_dns2)

    frame_btn = tk.Frame(self.root, pady=10)
    frame_btn.pack(fill="x", padx=15)

    tk.Button(
        frame_btn,
        text="➕ เพิ่มใหม่",
        command=self.add_profile,
        bg="#27ae60",
        fg="white",
        width=9,
    ).pack(side="left", padx=2)
    tk.Button(
        frame_btn,
        text="💾 บันทึกแก้ไข",
        command=self.save_profile,
        bg="#f39c12",
        fg="white",
        width=9,
    ).pack(side="left", padx=2)
    tk.Button(
        frame_btn,
        text="🗑️ ลบโปรไฟล์",
        command=self.delete_profile,
        bg="#c0392b",
        fg="white",
        width=9,
    ).pack(side="left", padx=2)

    tk.Button(
        frame_btn,
        text="🚀 กดใช้งานทันที (Apply)",
        command=self.apply_current,
        bg="#2980b9",
        fg="white",
        font=("Arial", 9, "bold"),
    ).pack(side="right", padx=2)

    self.startup_var = tk.BooleanVar(value=False)
    ttk.Checkbutton(
        self.root,
        text="เริ่มโปรแกรมอัตโนมัติเมื่อเข้าสู่ Windows (ย่อไว้ที่ system tray)",
        variable=self.startup_var,
        command=self.on_startup_setting_changed,
    ).pack(anchor="w", padx=18, pady=(0, 6))

    self.status_var = tk.StringVar(value="กำลังตรวจสอบ Wi-Fi...")
    ttk.Label(self.root, textvariable=self.status_var, anchor="w").pack(
        fill="x", padx=18, pady=(0, 8)
    )

    if self.adapters:
      self.adapter_combo.set(self.adapters[0])
      self.on_adapter_select_from_dropdown(None)

    if self.profiles:
      first_key = list(self.profiles.keys())[0]
      self.profile_combo.set(first_key)
      self.load_profile_data(first_key)

  def toggle_ip_mode(self):
    if self.auto_ip_var.get():
      self.ent_ip.config(state="disabled")
      self.ent_mask.config(state="disabled")
      self.ent_gw.config(state="disabled")
      self.chk_auto_dns.config(state="normal")
    else:
      self.ent_ip.config(state="normal")
      self.ent_mask.config(state="normal")
      self.ent_gw.config(state="normal")
      self.auto_dns_var.set(False)
      self.chk_auto_dns.config(state="disabled")
      self.toggle_dns_mode()

  def toggle_dns_mode(self):
    if self.auto_dns_var.get():
      self.ent_dns1.config(state="disabled")
      self.ent_dns2.config(state="disabled")
    else:
      self.ent_dns1.config(state="normal")
      self.ent_dns2.config(state="normal")

  def scan_adapters(self):
    self.adapters_info = get_network_adapters_info()
    self.adapters = list(self.adapters_info.keys())
    self.adapter_combo["values"] = self.adapters
    if self.adapters:
      self.adapter_combo.set(self.adapters[0])
      self.on_adapter_select_from_dropdown(None)
    messagebox.showinfo(
        "สแกนสำเร็จ",
        f"สแกนพบ Network Adapters ทั้งหมด {len(self.adapters)} รายการ",
    )

  def on_adapter_select_from_dropdown(self, event):
    selected_adapter = self.adapter_combo.get()
    info = self.adapters_info.get(selected_adapter)
    if info:
      self.auto_ip_var.set(info.get("is_dhcp", False))
      self.toggle_ip_mode()

      self.ent_ip.delete(0, tk.END)
      self.ent_ip.insert(0, info.get("ip", ""))

      self.ent_mask.delete(0, tk.END)
      self.ent_mask.insert(0, info.get("mask", "255.255.255.0"))

      self.ent_gw.delete(0, tk.END)
      self.ent_gw.insert(0, info.get("gw", ""))

      self.auto_dns_var.set(info.get("is_dhcp_dns", False))
      self.toggle_dns_mode()

      self.ent_dns1.delete(0, tk.END)
      self.ent_dns1.insert(0, info.get("dns1", ""))

      self.ent_dns2.delete(0, tk.END)
      self.ent_dns2.insert(0, info.get("dns2", ""))

  def on_profile_select(self, event):
    name = self.profile_combo.get()
    self.load_profile_data(name)

  def load_profile_data(self, name):
    data = self.profiles.get(name)
    if data:
      self.ent_pro_name.delete(0, tk.END)
      self.ent_pro_name.insert(0, name)
      self.ent_ssid.delete(0, tk.END)
      self.ent_ssid.insert(0, data.get("ssid", ""))
      self.adapter_combo.set(data.get("adapter", ""))

      is_auto_ip = data.get("is_auto_ip", False)
      self.auto_ip_var.set(is_auto_ip)
      self.toggle_ip_mode()

      self.ent_ip.delete(0, tk.END)
      self.ent_ip.insert(0, data.get("ip", ""))
      self.ent_mask.delete(0, tk.END)
      self.ent_mask.insert(0, data.get("mask", ""))
      self.ent_gw.delete(0, tk.END)
      self.ent_gw.insert(0, data.get("gw", ""))

      is_auto_dns = data.get("is_auto_dns", False)
      self.auto_dns_var.set(is_auto_dns)
      self.toggle_dns_mode()

      self.ent_dns1.delete(0, tk.END)
      self.ent_dns1.insert(0, data.get("dns1", ""))
      self.ent_dns2.delete(0, tk.END)
      self.ent_dns2.insert(0, data.get("dns2", ""))

  def add_profile(self):
    name = self.ent_pro_name.get().strip()
    if not name:
      messagebox.showwarning("แจ้งเตือน", "กรุณาใส่ชื่อโปรไฟล์")
      return
    if not self.validate_ssid_mapping(name):
      return
    self.save_current_to_dict(name)
    self.profile_combo["values"] = list(self.profiles.keys())
    self.profile_combo.set(name)
    self.save_profiles()
    messagebox.showinfo("สำเร็จ", f"เพิ่มโปรไฟล์ '{name}' แล้ว")

  def save_profile(self):
    name = self.profile_combo.get()
    if not name or name not in self.profiles:
      messagebox.showwarning("แจ้งเตือน", "กรุณาเลือกโปรไฟล์ที่ต้องการแก้ไขก่อน")
      return
    new_name = self.ent_pro_name.get().strip()
    if not new_name:
      return
    if not self.validate_ssid_mapping(new_name, ignored_profile=name):
      return
    if new_name != name:
      del self.profiles[name]
      self.last_applied_profile = None

    self.save_current_to_dict(new_name)
    self.profile_combo["values"] = list(self.profiles.keys())
    self.profile_combo.set(new_name)
    self.save_profiles()
    messagebox.showinfo("สำเร็จ", f"บันทึกการแก้ไขโปรไฟล์ '{new_name}' แล้ว")

  def delete_profile(self):
    name = self.profile_combo.get()
    if not name or name not in self.profiles:
      return
    if messagebox.askyesno(
        "ยืนยันการลบ", f"คุณต้องการลบโปรไฟล์ '{name}' ใช่หรือไม่?"
    ):
      del self.profiles[name]
      self.save_profiles()
      self.profile_combo["values"] = list(self.profiles.keys())
      self.profile_combo.set("")
      messagebox.showinfo("สำเร็จ", "ลบโปรไฟล์เรียบร้อยแล้ว")

  def save_current_to_dict(self, name):
    self.profiles[name] = {
        "ssid": self.ent_ssid.get().strip(),
        "adapter": self.adapter_combo.get(),
        "is_auto_ip": self.auto_ip_var.get(),
        "ip": self.ent_ip.get().strip(),
        "mask": self.ent_mask.get().strip(),
        "gw": self.ent_gw.get().strip(),
        "is_auto_dns": self.auto_dns_var.get(),
        "dns1": self.ent_dns1.get().strip(),
        "dns2": self.ent_dns2.get().strip(),
    }

  def validate_ssid_mapping(self, profile_name, ignored_profile=None):
    ssid = self.ent_ssid.get().strip()
    if not ssid:
      return True
    for name, profile in self.profiles.items():
      if name != ignored_profile and name != profile_name:
        existing_ssid = profile.get("ssid", "").strip()
        if existing_ssid.casefold() == ssid.casefold():
          messagebox.showwarning(
              "SSID ซ้ำ",
              f"Wi-Fi '{ssid}' ถูกผูกกับโปรไฟล์ '{name}' อยู่แล้ว",
          )
          return False
    return True

  def apply_current(self):
    adapter = self.adapter_combo.get()
    is_auto_ip = self.auto_ip_var.get()
    ip = self.ent_ip.get().strip()
    mask = self.ent_mask.get().strip()
    gw = self.ent_gw.get().strip()
    is_auto_dns = self.auto_dns_var.get()
    dns1 = self.ent_dns1.get().strip()
    dns2 = self.ent_dns2.get().strip()

    success, msg = apply_network_settings(
        adapter, is_auto_ip, ip, mask, gw, is_auto_dns, dns1, dns2
    )
    if success:
      messagebox.showinfo("สำเร็จ", f"เปลี่ยนการตั้งค่าบน [{adapter}] สำเร็จ")
    else:
      messagebox.showerror("ผิดพลาด", msg)

  def find_profile_for_ssid(self, ssid):
    normalized_ssid = ssid.casefold()
    for name, profile in self.profiles.items():
      if profile.get("ssid", "").strip().casefold() == normalized_ssid:
        return name, profile
    return None, None

  def check_wifi_connection(self):
    try:
      ssid = get_connected_wifi_ssid()
      if not ssid:
        self.connected_ssid = None
        self.last_applied_profile = None
        self.status_var.set("ยังไม่ได้เชื่อมต่อ Wi-Fi")
      else:
        if ssid.casefold() != (self.connected_ssid or "").casefold():
          self.last_applied_profile = None
        self.connected_ssid = ssid

        profile_name, profile = self.find_profile_for_ssid(ssid)
        if not profile:
          self.status_var.set(
              f"เชื่อมต่อ Wi-Fi: {ssid} (ยังไม่มีโปรไฟล์ที่ผูกไว้)"
          )
        elif profile_name != self.last_applied_profile:
          success, message = apply_network_settings(
              profile.get("adapter", ""),
              profile.get("is_auto_ip", False),
              profile.get("ip", ""),
              profile.get("mask", ""),
              profile.get("gw", ""),
              profile.get("is_auto_dns", False),
              profile.get("dns1", ""),
              profile.get("dns2", ""),
          )
          if success:
            self.last_applied_profile = profile_name
            self.status_var.set(
                f"เชื่อมต่อ {ssid} — ใช้โปรไฟล์ '{profile_name}' แล้ว"
            )
          else:
            self.status_var.set(
                f"ใช้โปรไฟล์ '{profile_name}' ไม่สำเร็จ: {message}"
            )
        else:
          self.status_var.set(
              f"เชื่อมต่อ {ssid} — โปรไฟล์ '{profile_name}' ทำงานอยู่"
          )
    except (OSError, subprocess.SubprocessError, RuntimeError) as error:
      self.status_var.set(f"ตรวจสอบ Wi-Fi ไม่สำเร็จ: {error}")
    finally:
      self.root.after(WIFI_POLL_INTERVAL_MS, self.check_wifi_connection)

  def create_tray_image(self):
    image = Image.new("RGB", (64, 64), "#2980b9")
    draw = ImageDraw.Draw(image)
    draw.arc((12, 12, 52, 52), 205, 335, fill="white", width=5)
    draw.arc((20, 22, 44, 46), 205, 335, fill="white", width=5)
    draw.ellipse((29, 48, 35, 54), fill="white")
    return image

  def start_tray_icon(self):
    menu = pystray.Menu(
        pystray.MenuItem("เปิดหน้าต่าง", self.show_window, default=True),
        pystray.MenuItem("ออกจากโปรแกรม", self.exit_application),
    )
    self.tray_icon = pystray.Icon(
        "network_manager",
        self.create_tray_image(),
        "Network Manager",
        menu,
    )
    threading.Thread(target=self.tray_icon.run, daemon=True).start()

  def show_window(self, icon=None, item=None):
    self.root.after(0, self.restore_window)

  def restore_window(self):
    self.root.deiconify()
    self.root.lift()

  def hide_to_tray(self):
    self.root.withdraw()

  def on_startup_setting_changed(self):
    enabled = self.startup_var.get()
    try:
      set_startup_enabled(enabled)
    except OSError as error:
      self.startup_var.set(not enabled)
      messagebox.showerror(
          "ตั้งค่าไม่สำเร็จ",
          f"ไม่สามารถเปลี่ยนการเริ่มโปรแกรมพร้อม Windows ได้: {error}",
      )

  def exit_application(self, icon=None, item=None):
    if self.tray_icon:
      self.tray_icon.stop()
    self.root.after(0, self.root.destroy)


if __name__ == "__main__":
  root = tk.Tk()
  app = NetworkManagerApp(root)
  if "--minimized" in sys.argv[1:]:
    root.withdraw()
  root.mainloop()