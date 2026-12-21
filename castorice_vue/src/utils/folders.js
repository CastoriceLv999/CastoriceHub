// Folders the Agent's file tools may read (Settings → Data and privacy). The backend checks each
// folder when the settings are saved (castorice_backend/configuration.py); this tidies what the user
// typed and catches the obvious mistakes before then.
export const MAX_FOLDERS = 1000

const comparable = folder => folder.replace(/\//g, '\\').replace(/\\+$/, '').toLowerCase()
const sameFolder = (a, b) => comparable(a) === comparable(b)

// The folders whose path contains `query`, ignoring case and the kind of slash.
export function filterFolders(folders, query) {
  const text = comparable(String(query ?? '').trim())
  return text ? folders.filter(folder => comparable(folder).includes(text)) : folders
}

// Returns { folders, error }: the list with the folder added, or the unchanged list and why not.
export function addFolder(folders, input) {
  const folder = String(input ?? '').trim().replace(/^"(.*)"$/, '$1').trim()
  if (!folder) return { folders, error: '请输入文件夹路径' }
  if (/^[\\/]{2}/.test(folder)) return { folders, error: '不能授权网络路径，请选择本机文件夹' }
  if (!/^[a-zA-Z]:[\\/]|^\//.test(folder)) return { folders, error: '请填写文件夹的完整路径，例如 D:\\资料' }
  if (/^([a-zA-Z]:)?[\\/]*$/.test(folder)) return { folders, error: '不能授权整个磁盘，请选择其中的文件夹' }
  if (folders.some(item => sameFolder(item, folder))) return { folders, error: '这个文件夹已经授权' }
  if (folders.length >= MAX_FOLDERS) return { folders, error: `最多可以授权 ${MAX_FOLDERS} 个文件夹` }
  return { folders: [...folders, folder], error: '' }
}
